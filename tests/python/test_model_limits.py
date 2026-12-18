"""Suggested quota limits, and the endpoint that declares a quota profile.

    python tests/run.py model_limits

The MOST IMPORTANT guard in this file: every entry of `KNOWN_LIMITS` has to PARSE
into a real `QuotaRule`. `CanaryPolicy.from_settings` silently skips a broken rule
(a plain `continue`), so one misspelled field name produces a `quota_profiles`
entry that yields zero rules. The operator sees "declared" on the Diagnostics
page, turns the canary on, and every task still falls back to legacy with nobody
able to say why. This test turns that silent failure into a red CI run."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-limits-')

import config as cfg  # noqa: E402
import fast_path_runtime  # noqa: E402
import model_limits  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def policy_with(profile):
    """A canary policy whose only quota profile is `profile`."""
    return fast_path_runtime.CanaryPolicy.from_settings(
        {
            'context_runtime': {
                'mode': 'canary',
                'canary': {'allocation_basis_points': 100, 'quota_profiles': [profile]},
            }
        }
    )


# ---- 1. Every entry parses into a real QuotaRule (the guard against silent loss) ----
expect('KNOWN_LIMITS không rỗng', len(model_limits.KNOWN_LIMITS) > 0)

for limit in model_limits.KNOWN_LIMITS:
    rules = policy_with(model_limits.as_quota_profile(limit)).rules
    limit_id = limit['id']
    expect(
        f"'{limit_id}' parse ra ĐÚNG 1 QuotaRule (không bị bỏ qua im lặng)",
        len(rules) == 1,
    )
    if not rules:
        continue
    rule = rules[0]
    expect(f"'{limit_id}' giữ nguyên rolling_tpm", rule.rolling_tpm == limit['rolling_tpm'])
    expect(f"'{limit_id}' suy ra hard_max_input_tokens > 0", rule.hard_max_input_tokens > 0)
    expect(f"'{limit_id}' chừa chỗ cho câu trả lời", rule.reserved_output_tokens > 0)
    expect(
        f"'{limit_id}' hard_max_input nhỏ hơn cửa sổ ngữ cảnh",
        rule.hard_max_input_tokens < limit['context_window'],
    )

# ---- 2. as_quota_profile keeps config fields only, not the notes meant for people ----
profile_keys = set(model_limits.as_quota_profile(model_limits.KNOWN_LIMITS[0]))
expect(
    'as_quota_profile bỏ note/source/verify khỏi cấu hình',
    not ({'note', 'source', 'verify'} & profile_keys),
)
expect(
    'as_quota_profile giữ đủ trường bắt buộc',
    {'provider', 'model_pattern', 'rolling_tpm', 'context_window', 'reserved_output_tokens'}
    <= profile_keys,
)

# ---- 3. suggest_profiles ----
suggest = model_limits.suggest_profiles
expect('suggest_profiles: groq có gợi ý', len(suggest('groq')) > 0)
expect(
    'suggest_profiles: lọc đúng theo model',
    all('llama' in s['model_pattern'] for s in suggest('groq', 'llama-3.3-70b-versatile')),
)
expect('suggest_profiles: provider chưa tra → RỖNG, không bịa', suggest('provider-la-hoac') == [])
expect('suggest_profiles: provider rỗng → rỗng', suggest('') == [])
expect('suggest_profiles: không phân biệt hoa thường', len(suggest('GROQ')) > 0)
expect('known_providers nêu groq', 'groq' in model_limits.known_providers())

# Every entry has to admit it is a number TO BE CHECKED. Presenting a suggested limit as
# certain is the quickest way for admission to let through the very request it should stop.
expect(
    'mọi mục đều mang cờ verify',
    all(limit.get('verify') is True for limit in model_limits.KNOWN_LIMITS),
)
expect(
    'mọi mục đều ghi nguồn tra',
    all(str(limit.get('source') or '').strip() for limit in model_limits.KNOWN_LIMITS),
)

# ---- 4. The endpoint that declares a quota ----
import main  # noqa: E402


def runtime_section():
    return cfg.read_settings()['context_runtime']


async def check_quota_endpoint():
    apply_quota = main.runtime_quota_apply

    result = await apply_quota(provider='provider-la-hoac', model='', paths='')
    expect(
        'endpoint: provider chưa biết → 404, không bịa số',
        getattr(result, 'status_code', 0) == 404,
    )

    result = await apply_quota(provider='groq', model='', paths='khong_co_that')
    expect('endpoint: đường canary sai tên → 400', getattr(result, 'status_code', 0) == 400)

    result = await apply_quota(provider='groq', model='', paths='canary')
    expect('endpoint: áp cho một đường → ok', isinstance(result, dict) and result.get('ok'))
    expect('endpoint: chỉ áp đúng đường được nêu', result.get('da_ap_cho') == ['canary'])
    expect(
        'endpoint: có nhắc phải đối chiếu gói cước thật',
        bool(result.get('can_doi_chieu')) and 'GỢI Ý' in result.get('luu_y', ''),
    )

    expect(
        'endpoint: quota đã vào settings thật',
        len(runtime_section()['canary']['quota_profiles']) > 0,
    )
    expect(
        'endpoint: đường KHÁC không bị đụng',
        runtime_section()['readonly_canary']['quota_profiles'] == [],
    )

    # What actually matters: once the quota is declared, turning the canary on is no longer
    # blocked.
    status, _payload = main.canary_set_decision('canary', 100, runtime_section()['canary'], False)
    expect('khai quota xong thì bật canary không còn bị chặn', status == 0)

    # Empty paths: apply to every path that takes quota profiles.
    result = await apply_quota(provider='groq', model='', paths='')
    applied_to = result.get('da_ap_cho') or []
    expect('endpoint: paths rỗng → áp cho nhiều đường', len(applied_to) > 1)
    expect(
        "endpoint: KHÔNG áp cho đường dùng 'models' thay vì 'quota_profiles'",
        'model_router_canary' not in applied_to,
    )


asyncio.run(check_quota_endpoint())

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_model_limits: tất cả pass')
