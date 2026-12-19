"""Three token-saving levels instead of asking the user to understand ten canary paths.

    python tests/run.py runtime_preset

Real feedback on the earlier page: "không hiểu trang này và không biết sử dụng như nào, UX/UI
thì quá tệ", "ấn vào đặt thì không có gì diễn ra", "công tắc trùm cũng không hiểu ý nghĩa".
All three point at one mistake: the internal model (10 canaries, basis points, a mode switch)
was laid out raw for the user to assemble.

What this file insists on: a level must REALLY change state, and may only include paths that
run under the default settings, because switching on a path that fails closed only feels on.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import copy
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-preset-')

import config as cfg  # noqa: E402
import main  # noqa: E402

_fails = []
FULL_ALLOCATION = 10000
PRESETS = main.RUNTIME_PRESETS
DEFAULT_RUNTIME = cfg._DEFAULT['context_runtime']


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def preset_paths():
    """Every (level, path) pair the presets switch on."""
    return [(level, path) for level, preset in PRESETS.items() for path in preset['duong']]


def saved_runtime():
    return cfg.read_settings()['context_runtime']


# ---- 1. Three levels, described in plain words ----
check('có đúng ba mức', set(PRESETS) == {'off', 'saving', 'max'})
for level, preset in PRESETS.items():
    check(f"mức '{level}' có nhãn tiếng Việt", bool(preset.get('nhan')))
    check(f"mức '{level}' có mô tả nói được đánh đổi", len(preset.get('mo_ta') or '') > 40)

# A higher level switches on more, never a different set.
check('Tắt không bật gì', PRESETS['off']['duong'] == {})
check('Tiết kiệm bật ít hơn Tối đa', set(PRESETS['saving']['duong']) < set(PRESETS['max']['duong']))

# ---- 2. Only paths that run under the default settings ----
# A path that fails closed would look switched on while every turn still took the old route,
# the very trap _canary_inert_reason guards against. A path that needs a quota must declare it
# from the endpoint before switching on; a path that needs an allowlist, empty by default, must
# never be in a preset, since there is no safe way to fill it automatically.
for level, path in preset_paths():
    default_entry = dict(DEFAULT_RUNTIME.get(path) or {})
    needs_allowlist = 'capability_profiles' in default_entry or 'allowed_slugs' in default_entry
    check(
        f"mức '{level}': '{path}' không đòi allowlist (mặc định rỗng = chết câm)",
        not needs_allowlist,
    )

# Every path named in a preset must be a real canary.
known_canaries = main._canary_keys()
for level, path in preset_paths():
    check(f"mức '{level}': '{path}' là canary có thật", path in known_canaries)

# ---- 3. Recognising the level in use ----
check('mặc định là Tắt', main.current_preset(DEFAULT_RUNTIME) == 'off')

runtime = copy.deepcopy(DEFAULT_RUNTIME)
runtime['mode'] = 'canary'
for path in PRESETS['saving']['duong']:
    runtime[path]['allocation_basis_points'] = FULL_ALLOCATION
check('bật đủ 3 đường → nhận ra là Tiết kiệm', main.current_preset(runtime) == 'saving')

# The right paths on but the master switch still on shadow must NOT read as on: nothing runs.
# This is exactly what happened before.
runtime['mode'] = 'shadow'
check(
    'đúng đường nhưng mode shadow → KHÔNG báo là Tiết kiệm',
    main.current_preset(runtime) != 'saving',
)

runtime['mode'] = 'canary'
runtime['write_canary']['allocation_basis_points'] = 500
check(
    'chỉnh tay lệch chuẩn → báo custom, không im lặng nhận bừa',
    main.current_preset(runtime) == 'custom',
)


# ---- 4. The endpoint really changes state ----
async def exercise_endpoint():
    set_level = main.runtime_preset_set
    reply = await set_level(level='khong_co')
    check('mức không tồn tại → 400', getattr(reply, 'status_code', 0) == 400)

    # Start from Off. A fresh install ships at the deepest saving level, so measuring from the
    # initial state would find the three paths already on and `da_bat` empty: red because the
    # baseline moved, not because the endpoint broke.
    await set_level(level='off')
    reply = await set_level(level='saving')
    check('đổi sang Tiết kiệm → ok', isinstance(reply, dict) and reply.get('ok'))
    check('báo rõ đã bật những gì (không im lặng)', len(reply.get('da_bat') or []) == 3)

    current = saved_runtime()
    check('công tắc trùm tự sang canary, không bắt user tự hiểu', current.get('mode') == 'canary')
    for path in PRESETS['saving']['duong']:
        check(
            f"'{path}' đã bật thật trong settings",
            current[path]['allocation_basis_points'] == FULL_ALLOCATION,
        )
    check('đọc lại nhận đúng mức', main.current_preset(current) == 'saving')

    # Going back must be cheap: Off returns everything to zero.
    reply = await set_level(level='off')
    check('đổi sang Tắt → ok', isinstance(reply, dict) and reply.get('ok'))
    check('báo rõ đã tắt những gì', len(reply.get('da_tat') or []) == 3)
    current = saved_runtime()
    allocations = [
        int((entry or {}).get('allocation_basis_points') or 0)
        for entry in current.values()
        if isinstance(entry, dict) and 'allocation_basis_points' in entry
    ]
    check('mọi đường đã về 0', all(value == 0 for value in allocations))

    # Max then down to Saving must switch the extra paths OFF, not keep adding.
    await set_level(level='max')
    current = saved_runtime()
    check(
        'Tối đa bật cả đường tắt nhanh',
        current['canary']['allocation_basis_points'] == FULL_ALLOCATION,
    )
    await set_level(level='saving')
    current = saved_runtime()
    check(
        'hạ mức thì TẮT phần dư, không cộng dồn', current['canary']['allocation_basis_points'] == 0
    )

    # Changing level must not drop sibling settings (the old one-level merge trap).
    check('đổi mức không làm mất quota_profiles', 'quota_profiles' in current['canary'])


asyncio.run(exercise_endpoint())

# ---- 5. The page really draws the three buttons ----
# A correct backend the UI never uses is as good as missing; tpm_window fell into that once.
# The buttons sit at the top of the Usage page, no longer on a page of their own in the rail.
usage_js = (ROOT / 'dashboard' / 'usage.js').read_text(encoding='utf-8')
check('giao diện có dùng danh sách mức', 'd.danh_sach' in usage_js)
check(
    'giao diện tô đậm mức đang dùng',
    'preset.id === d.muc' in usage_js and "(isCurrent ? ' on' : '')" in usage_js,
)
check(
    'có gắn sự kiện bấm mức',
    'function wireLevelPicker(' in usage_js and "querySelectorAll('[data-muc]')" in usage_js,
)
check(
    'bấm xong có phản hồi nhìn thấy được (không im lặng như bản cũ)',
    'tk-muc-toast' in usage_js and 'view.levelToast = toastHtml(' in usage_js,
)
# The raw canary table (allocations in basis points, path names, quotas, allowlists) is gone
# from the screen, not just collapsed: that is operator language. Operators still have
# `/runtime/canary` and `/runtime/diagnostics`.
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
check(
    'CANARY: bảng canary thô không còn trước mắt người dùng',
    'rt-adv' not in console_js and 'rt-bps' not in console_js and 'rt-adv' not in usage_js,
)
main_py = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check('nhưng đường API cho người vận hành vẫn còn', '/runtime/canary' in main_py)
check("tên trang không còn chung chung là 'Chẩn đoán'", '"Chẩn đoán"' not in console_js)

print()
if _fails:
    print(f'THẤT BẠI {len(_fails)}: {_fails}')
    sys.exit(1)
print('OK - test_runtime_preset: tất cả pass')
