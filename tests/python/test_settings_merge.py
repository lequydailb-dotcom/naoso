"""RECURSIVE settings merge, plus the endpoint that sets a canary safely.

    python tests/run.py settings_merge

Why this file exists: `read_settings()` used to lay the user's settings over the defaults with
a ONE-LEVEL `.update()`, while the important knob sits TWO levels deep
(`context_runtime.canary.allocation_basis_points`). Hand-writing that one field replaced the
whole sub-dict and dropped `quota_profiles`; with fail-closed treating missing quota as a
reason to fall back to legacy, the result was turning the canary on and waiting for something
that never ran, silently, with no error.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import copy
import itertools
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-merge-')

import config as cfg  # noqa: E402

_fails = []
# Each write gets a clearly DIFFERENT mtime, independent of the wall clock.
_write_times = itertools.count(1_600_000_000 + 60, 60)
USER_CHOSE_LEVEL = {'level': 'off', 'source': 'user', 'at': '2026-01-01T00:00:00+00:00'}
QUOTA_DECLARED = {
    'quota_profiles': [{'model': 'm', 'rolling_tpm': 12000}],
    'capability_profiles': ['x'],
}
NOTHING_DECLARED = {'quota_profiles': [], 'capability_profiles': []}


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def _write(data):
    """Write a RAW settings.json carrying the "the user picked a level" stamp.

    That stamp is not a detail. The factory level is Super saver, so `read_settings` RAISES the
    allocation of a machine that never picked a level to 10000 (see
    `config._ap_muc_mac_dinh`). This file measures something else entirely, whether
    `_deep_merge` keeps sibling fields, so if the default-raise ran here every number written
    would be overwritten and the test would go red for a reason unrelated to what it checks.
    """
    data = copy.deepcopy(data)
    data.setdefault('context_runtime', {}).setdefault('preset_choice', dict(USER_CHOSE_LEVEL))
    cfg.SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    cfg.SETTINGS_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    # Move the timestamp after every write.
    #
    # `read_settings` caches by (mtime_ns, size). This test writes two contents of the SAME
    # LENGTH in a row (allocation 100, then 250), so if the file system reports the same
    # mtime_ns the second read hits the stale cache and the hot-reload check fails wrongly.
    # Measured: random red about 1 run in 3, even on a clean tree from origin/main.
    #
    # This is a REAL limit of the cache, not only of the test: a user editing by hand twice
    # within one clock tick, keeping the length, slips the same way. The cache is not tightened
    # with a content hash because `read_settings` is on the hot path of every chat turn; the
    # limit is written down here instead.
    stamp = next(_write_times)
    os.utime(cfg.SETTINGS_PATH, (stamp, stamp))


def runtime_settings():
    return cfg.read_settings()['context_runtime']


def canary_allocation(name='canary'):
    return runtime_settings()[name]['allocation_basis_points']


# ---- 1. _deep_merge on its own ----
# (label, base, patch, expected)
MERGE_CASES = [
    (
        '_deep_merge: gộp sâu, giữ field anh em',
        {'a': {'b': {'x': 1, 'y': 2}}},
        {'a': {'b': {'x': 9}}},
        {'a': {'b': {'x': 9, 'y': 2}}},
    ),
    (
        '_deep_merge: giữ nhánh anh em cùng cấp',
        {'a': {'b': 1, 'c': 2}},
        {'a': {'b': 9}},
        {'a': {'b': 9, 'c': 2}},
    ),
    (
        '_deep_merge: kiểu khác nhau thì THAY, không gộp',
        {'a': {'b': 1}},
        {'a': 'chuỗi'},
        {'a': 'chuỗi'},
    ),
    (
        '_deep_merge: list THAY chứ không nối (luật trùng là ý sai)',
        {'a': [1, 2]},
        {'a': [3]},
        {'a': [3]},
    ),
    ('_deep_merge: patch rỗng không đụng gì', {'a': 1}, {}, {'a': 1}),
    ('_deep_merge: patch None không nổ', {'a': 1}, None, {'a': 1}),
]
for label, base, patch, expected in MERGE_CASES:
    check(label, cfg._deep_merge(base, patch) == expected)

# ---- 2. The exact trap that was found, through the real read_settings ----
_write({'context_runtime': {'canary': {'allocation_basis_points': 100}}})
context_runtime = runtime_settings()
canary = context_runtime['canary']
check('bẫy đã chết: ghi 1 field không làm mất quota_profiles', 'quota_profiles' in canary)
check(
    'bẫy đã chết: ghi 1 field không làm mất salt/channels',
    'salt' in canary and 'channels' in canary,
)
check('bẫy đã chết: policy_version của canary còn nguyên', bool(canary.get('policy_version')))
# readonly_canary HAS capability_profiles (the fast path does not: it calls no tools).
check(
    'bẫy đã chết: canary có allowlist thì allowlist cũng còn',
    'capability_profiles' in runtime_settings()['readonly_canary'],
)
check('giá trị mới vẫn ăn', canary.get('allocation_basis_points') == 100)
check('nhánh anh em cùng cấp (mode) còn nguyên', context_runtime.get('mode') == 'shadow')
check(
    'canary KHÁC không bị đụng tới',
    context_runtime.get('readonly_canary', {}).get('allocation_basis_points') == 0,
)

# ---- 3. Hot reload: editing the file takes effect at once, no restart ----
# This is what makes rolling a canary back instant. If it broke, every rollout procedure built on
# "set it back to 0 and you are done" would be wrong.
_write({'context_runtime': {'canary': {'allocation_basis_points': 250}}})
check('sửa settings.json ăn ngay, không cần restart', canary_allocation() == 250)

# ---- 4. The canary endpoint ----
os.environ.setdefault('NAOTA_SKIP_HEAVY_IMPORT', '1')
import main  # noqa: E402

canary_keys = main._canary_keys()
check(
    '_canary_keys lấy từ _DEFAULT, phủ đủ 10 đường',
    len(canary_keys) == 10 and 'write_canary' in canary_keys,
)

# Both directions: every key _canary_keys returns must be a dict with an allocation in _DEFAULT.
default_runtime = cfg._DEFAULT['context_runtime']
for key in canary_keys:
    check(
        f"_canary_keys '{key}' trỏ đúng một đường có thật",
        isinstance(default_runtime.get(key), dict)
        and 'allocation_basis_points' in default_runtime[key],
    )

inert_reason = main._canary_inert_reason
# An entry that HAS a quota_profiles field but leaves it EMPTY really is under-declared: warn.
check(
    '_canary_inert_reason: có trường quota nhưng rỗng → nêu lý do',
    'quota' in inert_reason({'quota_profiles': [], 'capability_profiles': ['x']}),
)
check(
    '_canary_inert_reason: có quota nhưng allowlist RỖNG → nêu lý do',
    'allowlist' in inert_reason({'quota_profiles': [{'a': 1}], 'capability_profiles': []}),
)
check(
    '_canary_inert_reason: đủ cả hai → không cản',
    inert_reason({'quota_profiles': [{'a': 1}], 'capability_profiles': ['x']}) == '',
)
# The fast path has NO capability_profiles because it calls no tools. Requiring that field there
# would wrongly refuse a valid configuration, so only fields the path really has are checked.
check(
    '_canary_inert_reason: đường không có allowlist thì không đòi allowlist',
    inert_reason({'quota_profiles': [{'a': 1}]}) == '',
)
# The three Phase 8 canaries have no quota_profiles of their own; they borrow
# context_sources/canary's. The first version of the guard blocked all three with the WRONG
# reason ("quota not declared"), found when a real deployment still hit quota errors. A wrong
# reason is more confusing than no block at all.
for key in ('memory_canary', 'lazy_skill_canary', 'conversation_state_canary'):
    status, _payload = main.canary_set_decision(
        key, 10000, dict(default_runtime[key]), False, mode='canary'
    )
    check(f"'{key}' bật được, không bị đòi quota mà nó không có", status == 0)


# ---- 5. The PURE decision function: this is the real guard ----
def decide(*args, **kwargs):
    return main.canary_set_decision(*args, **kwargs)


# Bad input is refused with 400 before anything else is weighed: (label, path, allocation).
for label, path, allocation in [
    ('quyết định: tên đường sai → 400', 'khong_co_that', 100),
    ('quyết định: allocation ngoài 0..10000 → 400', 'canary', 99999),
    ('quyết định: allocation âm → 400', 'canary', -1),
    ('quyết định: allocation không phải số → 400', 'canary', 'abc'),
]:
    status, _payload = decide(path, allocation, QUOTA_DECLARED, False)
    check(label, status == 400)

# `mode` is the OVERRIDING condition: every canary needs mode canary/on. The first version of
# this guard checked quota but FORGOT mode, letting through exactly the failure it was built to
# block: the endpoint said ok and nothing ran. Found when a real deployment still hit quota
# errors after being switched on.
status, payload = decide('canary', 100, QUOTA_DECLARED, False, mode='shadow')
check('quyết định: mode còn shadow → chặn 409 dù quota đã khai đủ', status == 409)
check('quyết định: nêu đúng nguyên nhân là mode', 'mode' in payload.get('error', ''))
status, _payload = decide('canary', 100, QUOTA_DECLARED, False, mode='off')
check('quyết định: mode off cũng chặn', status == 409)
status, _payload = decide('canary', 100, QUOTA_DECLARED, False, mode='on')
check('quyết định: mode on thì cho qua', status == 0)
status, _payload = decide('canary', 0, QUOTA_DECLARED, False, mode='shadow')
check('quyết định: tắt về 0 không bị mode chặn', status == 0)

status, payload = decide('canary', 100, NOTHING_DECLARED, False)
check('quyết định: bật đường sẽ fail-closed → chặn 409', status == 409)
check('quyết định: chặn kèm can_force để user còn quyết', payload.get('can_force') is True)
check(
    'quyết định: nêu ĐÚNG lý do (quota) chứ không nói chung chung',
    'quota' in payload.get('error', ''),
)

status, payload = decide('canary', 100, NOTHING_DECLARED, True)
check('quyết định: allow_inert=true thì cho qua', status == 0 and payload.get('ok'))

status, _payload = decide('canary', 100, QUOTA_DECLARED, False)
check('quyết định: khai đủ quota rồi thì bật thẳng, không cần ép', status == 0)

# The way back must be CHEAPER than the way forward, or operators will hesitate to try.
status, _payload = decide('canary', 0, NOTHING_DECLARED, False)
check('quyết định: tắt về 0 luôn được phép, kể cả khi cấu hình còn thiếu', status == 0)


async def _endpoint_tests():
    """The endpoint is now only a shell: read settings, ask the decision, write. The write is checked."""
    response = await main.runtime_canary_set(
        path='canary', allocation_basis_points=100, allow_inert=True
    )
    check(
        'endpoint: ghi được khi quyết định cho phép',
        isinstance(response, dict) and response.get('ok'),
    )
    check('endpoint: giá trị đã vào settings thật', canary_allocation() == 100)
    check(
        'endpoint: ghi xong KHÔNG làm mất quota_profiles',
        'quota_profiles' in runtime_settings()['canary'],
    )
    check('endpoint: ghi xong KHÔNG đụng canary khác', canary_allocation('readonly_canary') == 0)

    await main.runtime_canary_set(path='canary', allocation_basis_points=0)
    check('endpoint: tắt rồi thì settings về 0', canary_allocation() == 0)

    response = await main.runtime_canary_set(path='khong_co_that', allocation_basis_points=100)
    check(
        'endpoint: quyết định từ chối thì trả đúng status',
        getattr(response, 'status_code', 0) == 400,
    )


asyncio.run(_endpoint_tests())

print()
if _fails:
    print(f'THẤT BẠI {len(_fails)}: {_fails}')
    sys.exit(1)
print('OK - test_settings_merge: tất cả pass')
