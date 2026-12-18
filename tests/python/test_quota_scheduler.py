"""One shared TPM ledger for every place that calls a model.

    python tests/run.py quota_scheduler

The bug fixed: the tokens-per-minute limit belongs to the ACCOUNT, not to one code
path. Yet `admit_quota` only saw the reservations of the four canary paths, while
`usage_store.record` is called from ten places (legacy chat, background loops,
Kanban tasks, reminders, Telegram, CLI, Codex). Every non-canary turn burned real
quota out of sight, so the canary believed it had more room than it did and let
through exactly the request that broke the limit.

The easiest thing to get wrong is COUNTING TWICE: a canary turn both reserves and
then reports its real usage. The line is drawn here: reservations only cover what
is IN FLIGHT, and what has been spent lives in the ledger."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-qsched-')

import quota_scheduler as qs  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


WINDOW_S = 60

# ---- 1. The ledger on its own ----
qs.reset()
expect('chưa ghi gì → dùng 0', qs.used('groq', 'llama', WINDOW_S, now=1000.0) == 0)

qs.observe('groq', 'llama', 5000, now=1000.0)
qs.observe('groq', 'llama', 3000, now=1010.0)
expect('cộng dồn trong cửa sổ', qs.used('groq', 'llama', WINDOW_S, now=1020.0) == 8000)
# At now=1065 a 60 s window starts at 1005: the t=1000 entry drops out, t=1010 stays.
expect('ra khỏi cửa sổ thì rơi ra', qs.used('groq', 'llama', WINDOW_S, now=1065.0) == 3000)
expect('qua hết cửa sổ thì về 0', qs.used('groq', 'llama', WINDOW_S, now=1200.0) == 0)

for label, provider, model, expected in (
    ('tách theo model', 'groq', 'model-khac', 0),
    ('tách theo provider', 'openai', 'llama', 0),
    ('provider không phân biệt hoa thường', 'GROQ', 'llama', 8000),
):
    expect(label, qs.used(provider, model, WINDOW_S, now=1020.0) == expected)

# Bookkeeping is a side job: bad input must never raise and spoil a chat turn.
for junk in (None, 'abc', -5):
    qs.observe('groq', 'llama', junk, now=1020.0)
expect(
    'giá trị rác không làm đổi sổ và không nổ',
    qs.used('groq', 'llama', WINDOW_S, now=1020.0) == 8000,
)
expect(
    'snapshot nêu đúng mức dùng',
    qs.snapshot(WINDOW_S, now=1020.0).get('groq|llama') == 8000,
)

# ---- 2. The UNIVERSAL hook: every turn through usage_store.record lands in the ledger ----
qs.reset()
import usage_store  # noqa: E402

GROQ_MODEL = 'llama-3.3-70b-versatile'
usage_store.record('groq', GROQ_MODEL, 4000, 500)
expect(
    'usage_store.record tự nạp vào sổ cái dùng chung',
    qs.used('groq', GROQ_MODEL, WINDOW_S) == 4500,
)
# The point of it all: background loops, tasks and Telegram all call record(), so their
# spending is no longer invisible.
usage_store.record('groq', GROQ_MODEL, 2000, 0)
expect(
    'nguồn thứ hai (loop nền) cộng dồn vào cùng sổ',
    qs.used('groq', GROQ_MODEL, WINDOW_S) == 6500,
)

# ---- 3. admit_quota subtracts what other sources already burned ----
from context_runtime import ObserveRuntime  # noqa: E402

runtime_settings = {'context_runtime': {'mode': 'canary', 'retention_days': 14}}
work_dir = Path(tempfile.mkdtemp(prefix='naota-qsched-rt-'))
runtime = ObserveRuntime(work_dir / 'runtime', settings_reader=lambda: runtime_settings)
TPM_LIMIT = 12000


def new_turn(session_id):
    return runtime.start_turn(session_id, str(work_dir / 'brain'), 'dashboard')


def ask(session_id, model, prompt_tokens, output_tokens):
    """Start a turn and ask admit_quota for room; returns (trace, admission)."""
    trace = new_turn(session_id)
    admission = runtime.admit_quota(
        trace, 'groq', model, prompt_tokens, output_tokens, TPM_LIMIT, WINDOW_S
    )
    return trace, admission


qs.reset()
_trace, admission = ask('sid-quota', 'llama-x', 5000, 500)
expect('sổ trống: xin 5.500/12.000 → cho qua', admission.allowed is True)

# Now a background loop on the SAME account spends 10,000 tokens.
qs.observe('groq', 'llama-x', 10000)
_trace, admission = ask('sid-quota-2', 'llama-x', 5000, 500)
expect('loop nền đã đốt 10.000 → xin thêm 5.500 phải bị TỪ CHỐI', admission.allowed is False)
expect('từ chối đúng lý do rolling_tpm', admission.reason == 'rolling_tpm')
expect('số used đã bao gồm phần nguồn khác đốt', admission.used_tokens >= 10000)

# And back again: once the window is clear, requests pass.
qs.reset()
_trace, admission = ask('sid-quota-3', 'llama-x', 5000, 500)
expect('sổ sạch trở lại → cho qua', admission.allowed is True)

# ---- 4. NO double counting ----
# A canary turn reserves, then reports its real numbers. If admit_quota added the spent part
# from the reservation table AND from the ledger, it would choke its own throughput.
qs.reset()
trace, first = ask('sid-double', 'llama-dbl', 1000, 200)
expect('lượt đầu được nhận', first.allowed is True)
runtime.consume_quota(trace, first.reservation_id, 1000, 200)  # real numbers settle the hold
qs.observe('groq', 'llama-dbl', 1200)  # usage_store writes the ledger too

_trace, second = ask('sid-double-2', 'llama-dbl', 1000, 200)
expect('lượt sau vẫn được nhận (không bị đếm hai lần)', second.allowed is True)
expect('used chỉ tính 1.200 chứ không phải 2.400', second.used_tokens == 1200)

# ---- 5. Pairing rule: usage recorded into the runtime is also recorded into the ledger ----
# This fence keeps the bug just fixed from coming back. The ledger is the only source of
# truth for "how much was spent"; the reservation table only holds what is in flight. A
# future call site that writes to the runtime and forgets usage_store would recreate the
# INVISIBLE usage, and nothing would complain because both calls "work".
main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
main_lines = main_src.split('\n')
unpaired_lines = []
for index, line in enumerate(main_lines):
    if '_CONTEXT_RUNTIME.record_usage(' not in line:
        continue
    # usage_store.record has to show up a few lines above, in the same branch.
    lines_before = '\n'.join(main_lines[max(0, index - 8) : index])
    if 'usage_store.record(' not in lines_before:
        unpaired_lines.append(index + 1)

expect(
    'mọi chỗ ghi mức dùng vào runtime đều ghi kèm vào sổ cái dùng chung',
    not unpaired_lines,
)
if unpaired_lines:
    print('     dòng thiếu cặp:', unpaired_lines)
expect(
    'bất biến này có ý nghĩa (tìm thấy ít nhất vài cặp thật)',
    main_src.count('_CONTEXT_RUNTIME.record_usage(') >= 4,
)

# ---- 6. The numbers have to REACH a human eye ----
# The most repeated mistake on this branch: correct code, green tests, and no wire to what
# it serves. tpm_window was caught once: the API returned it and the page never drew it, so
# the number meant to answer "why was I blocked" was invisible right when it mattered.
#
# The rule changed SCOPE, it was not dropped. The Savings page merged into Usage and lost its
# diagnostics: tpm_window, quota_presets, canaries (in basis points), registry and
# engine_hien_tai speak the operator's language, not that of someone paying for tokens, so
# exactly those went. They still come from `/runtime/diagnostics` for whoever inspects the
# machine; no screen is obliged to draw them any more.
#
# What MUST be drawn now are the four fields of `/runtime/muc`, which answer the only
# question an end user has: which level should I pick.
usage_js = (ROOT / 'dashboard' / 'usage.js').read_text(encoding='utf-8')
for field in ('danh_sach', 'uoc_tinh', 'do_duoc', 'tu_chon'):
    expect(f"trang Mức dùng có vẽ trường '{field}' mà /runtime/muc trả về", field in usage_js)
expect(
    'CANARY: số liệu chẩn đoán vẫn còn đường lấy cho người vận hành',
    all(f'"{name}"' in main_src for name in ('tpm_window', 'quota_presets', 'engine_hien_tai')),
)

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_quota_scheduler: tất cả pass')
