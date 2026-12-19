"""Which way to go when a quota is exceeded: NEVER fall back to legacy.

    python tests/run.py quota_direction

The design flaw fixed here: when preflight refused a turn, the canary's reflex was
to fall back to legacy. That is right when the reason is "this request does not
suit the fast path". For a BUDGET reason it is exactly backwards, because legacy
is the path that sends MORE tokens: it spots a request that is too big and
answers with an even bigger one, which the provider then rejects.

That is the very case that stopped Naota on a 12,000 TPM Groq plan when a turn
needed 21,446 tokens."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import inspect
import os
import shutil
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-quotadir-')

import context_compiler  # noqa: E402
import model_limits  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


GROQ_MODEL = 'llama-3.3-70b-versatile'


# ---- 1. quota_block_reason tells "out of budget" apart from "wrong path for this" ----
def block_reason(decision, reasons):
    return context_compiler.quota_block_reason(
        {'preflight_decision': decision, 'preflight_reasons': reasons}
    )


REASON_CASES = [
    ('would_allow → không phải chuyện quota', 'would_allow', [], ''),
    ('vượt TPM → nhận ra là quota', 'would_reject', ['rolling_tpm'], 'rolling_tpm'),
    ('vượt cửa sổ ngữ cảnh → nhận ra là quota', 'would_reject', ['input_budget'], 'input_budget'),
    ('vượt ngân sách task → nhận ra là quota', 'would_reject', ['task_budget'], 'task_budget'),
    (
        'riêng phần bắt buộc đã không vừa → nhận ra là quota (nén thêm vô ích)',
        'would_reject',
        ['required_items'],
        'required_items',
    ),
    (
        'lý do KHÁC quota → trả rỗng để còn rơi về legacy cho đúng',
        'would_reject',
        ['ly_do_la'],
        '',
    ),
    ('would_allow thắng kể cả khi có mã lý do thừa', 'would_allow', ['rolling_tpm'], ''),
]
for label, decision, reasons, expected in REASON_CASES:
    expect(label, block_reason(decision, reasons) == expected)
expect('report rỗng không nổ', context_compiler.quota_block_reason({}) == '')
expect('report None không nổ', context_compiler.quota_block_reason(None) == '')

# ---- 2. fits_within: "unknown" is not the same as "does not fit" ----
expect(
    'Groq 12k không chứa nổi 21.446 token (đúng ca gốc)',
    model_limits.fits_within('groq', GROQ_MODEL, 21446) is False,
)
expect('Groq 12k chứa được 5.000 token', model_limits.fits_within('groq', GROQ_MODEL, 5000) is True)
expect(
    'provider chưa tra → None (chưa biết), KHÔNG phải False',
    model_limits.fits_within('provider-la', 'm', 21446) is None,
)

# ---- 3. The message to the user STATES THE NUMBERS and A WAY OUT ----
hint = model_limits.blocked_hint('groq', GROQ_MODEL, 21446, ('groq', 'openai', 'gemini'))
expect('báo lỗi nêu số token cần', '21,446' in hint)
expect('báo lỗi nêu hạn mức thật', '12,000' in hint)
expect('báo lỗi gợi ý provider người dùng ĐANG có', 'openai' in hint and 'gemini' in hint)
expect('báo lỗi KHÔNG gợi ý lại chính provider đang bị chặn', hint.count('groq') == 1)
# The case that tells the filters apart: the provider is blocked by its CONTEXT WINDOW yet
# still fits the TPM. Filtering on fits_within alone would put groq on the "switch to" list,
# telling the user to switch to the very provider that just refused them.
fits_tpm_hint = model_limits.blocked_hint('groq', GROQ_MODEL, 5000, ('groq', 'openai'))
expect(
    'provider bị chặn nhưng vẫn vừa TPM cũng KHÔNG được gợi ý lại',
    'đổi sang' in fits_tpm_hint and 'groq' not in fits_tpm_hint.split('đổi sang', 1)[1],
)
expect('báo lỗi luôn nêu lối ra không cần đổi provider', 'rút gọn' in hint)

alone_hint = model_limits.blocked_hint('groq', GROQ_MODEL, 21446, ())
expect('chưa cấu hình provider nào khác → không bịa ra lựa chọn', 'đổi sang' not in alone_hint)

# ---- 4. The path that was REALLY broken is Phase 8, not the fast path ----
#
# A correction to an earlier assumption: the fast path and the readonly path already refused
# and explained (compile_rejected -> reject with a message), so they never had this bug. The
# backwards one was Phase 8 (context_sources): it exists to REPLACE CLAUDE.md with a small
# capsule, yet when the compiler refused for being too big it fell back to legacy, which
# sends the whole CLAUDE.md plus MEMORY.md, far bigger than what was just refused.
from adaptive_context_runtime import AdaptiveContextCanary  # noqa: E402
from capability_registry import CapabilityRegistry  # noqa: E402
from context_compiler import ContextCompiler  # noqa: E402
from context_runtime import ObserveRuntime  # noqa: E402

API_KEY_FIELDS = {'groq': 'groq_api_key', 'openai': 'openai_api_key', 'gemini': 'gemini_api_key'}


def phase8_settings(rolling_tpm, max_input, providers=('groq', 'openai', 'gemini')):
    """Settings with every Phase 8 feature fully on and one Groq quota profile."""
    feature_on = {
        'allocation_basis_points': 10_000,
        'channels': ['dashboard'],
        'provider_kinds': ['api'],
    }
    groq_profile = {
        'id': 'groq-test',
        'provider': 'groq',
        'model_pattern': 'llama-*',
        'rolling_tpm': rolling_tpm,
        'max_input_tokens': max_input,
        'reserved_output_tokens': 600,
        'window_seconds': 60,
    }
    return {
        'model': {API_KEY_FIELDS[p]: 'khoa-gia' for p in providers},
        'context_runtime': {
            'mode': 'canary',
            'retention_days': 14,
            'conversation_state_canary': dict(feature_on, policy_version='cs-v1', salt='cs'),
            'memory_canary': dict(feature_on, policy_version='mem-v1', salt='mem'),
            'lazy_skill_canary': dict(feature_on, policy_version='sk-v1', salt='sk'),
            'context_sources': {'quota_profiles': [groq_profile]},
        },
    }


def plan_phase8_turn(settings, prefix, objective='Giải thích entropy là gì'):
    """Build the whole Phase 8 stack in a fresh temp folder and plan one Groq turn."""
    work_dir = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        brain = work_dir / 'brain'
        brain.mkdir(parents=True, exist_ok=True)
        registry = CapabilityRegistry(work_dir / 'registry')
        registry.refresh_tools(brain, [], {})
        runtime = ObserveRuntime(work_dir / 'runtime', settings_reader=lambda: settings)
        trace = runtime.start_turn('session-quota', str(brain), 'dashboard')
        trace.registry_revision = registry.revision(brain)
        canary = AdaptiveContextCanary(
            work_dir / 'state',
            registry,
            ContextCompiler(registry),
            runtime,
            settings_reader=lambda: settings,
        )
        return canary.prepare(
            trace,
            objective,
            brain,
            'session-quota',
            [],
            'dashboard',
            'groq',
            GROQ_MODEL,
            'api',
            lambda memory, skills: 'PROMPT LÕI',
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


# A roomy quota must run normally, which shows the harness is wired correctly.
plan = plan_phase8_turn(phase8_settings(rolling_tpm=12_000, max_input=8_000), 'naota-p8-ok-')
expect('hạn mức rộng: Phase 8 không từ chối', plan.action != 'reject')

# A quota so tight that even the REQUIRED part does not fit: the whole reason for this fix.
plan = plan_phase8_turn(phase8_settings(rolling_tpm=60, max_input=50), 'naota-p8-tight-')
message = plan.rejection_message or ''
expect('hạn mức siết: KHÔNG rơi về legacy (legacy còn to hơn)', plan.action != 'legacy')
expect('hạn mức siết: từ chối hẳn', plan.action == 'reject')
expect(
    'hạn mức siết: nêu đúng mã lý do quota',
    plan.reason in context_compiler.QUOTA_REASON_CODES,
)
expect('hạn mức siết: có câu giải thích cho người dùng', bool(message.strip()))
expect('hạn mức siết: nói rõ là CHƯA gửi request đi', 'chưa gửi' in message.lower())
expect(
    'hạn mức siết: gợi ý provider người dùng đang có',
    'openai' in plan.rejection_message or 'gemini' in plan.rejection_message,
)

# The caller in main must REALLY handle the reject action, or all of the above means nothing:
# a plan returning reject while the caller still treats "anything but use" as legacy.
import main  # noqa: E402

main_src = inspect.getsource(main)
reject_at = main_src.find('await _gateway_refusal(t, plan.rejection_message, "quota.rejected"')
use_at = main_src.find('system = (plan.system_prompt if plan.action == "use" and not t.persona')
expect('main có nhánh riêng cho action reject', reject_at != -1)
expect(
    'nhánh reject đứng TRƯỚC nhánh rơi về legacy',
    reject_at != -1 and use_at != -1 and reject_at < use_at,
)

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_quota_direction: tất cả pass')
