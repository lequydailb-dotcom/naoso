"""Raising the default saving level must REACH machines already installed,
without overriding anyone who picked a level themselves.

    python tests/run.py muc_mac_dinh

The trap guarded here: `write_settings` saves the WHOLE merged config, so the
first time a user clicks anything, that day's defaults get frozen into
settings.json, and `read_settings` then lays the file OVER the defaults. Result:
when the default is later raised to Optimised or Max saving, older installs
never see it; only brand new installs do. The same illness once hit
`provider_kinds`; this time it sits on the thing that decides how many tokens
every chat turn costs.

Why a signature instead of just raising the value: a 0 in the file means two
different things, "deliberately chose Off" and "nobody chose anything". So every
endpoint that changes the level stamps `preset_choice.source = "user"`, and an
update never touches a stamped config.

This test SIMULATES a raise of the default (swap `cfg.PRESET_MAC_DINH`, then read
again) rather than waiting for the real day. A migration that runs once in a
lifetime and has no test is only found broken on the day it runs, by which time
it has already shipped."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import copy
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-macdinh-')

import config as cfg  # noqa: E402
import main  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


FULL = 10000  # basis points: the path is on for every turn
USER_STAMP_AT = '2026-08-03T00:00:00+00:00'


def forget_cached_settings():
    cfg._SETTINGS_CACHE['sig'] = None


def write_raw_settings(raw):
    """Write settings.json directly (bypassing write_settings) and drop the read cache.

    The cache has to be dropped by hand: `read_settings` keys it on the file's
    (mtime, size), while this test swaps `PRESET_MAC_DINH` in memory and leaves the
    file alone. A cache hit would return a result computed with the OLD default and
    the test would end up measuring its own shadow."""
    cfg.SETTINGS_PATH.write_text(json.dumps(raw, ensure_ascii=False), encoding='utf-8')
    cfg._SETTINGS_CACHE['sig'] = None
    cfg._SETTINGS_CACHE['cfg'] = None


def remove_settings_file():
    try:
        cfg.SETTINGS_PATH.unlink()
    except OSError:
        pass
    forget_cached_settings()


def current_runtime():
    return cfg.read_settings().get('context_runtime') or {}


def runtime_if_default_were(level):
    """Read the settings as if the running build shipped with `level` as its default."""
    shipped_default = cfg.PRESET_MAC_DINH
    cfg.PRESET_MAC_DINH = level
    forget_cached_settings()
    try:
        return current_runtime()
    finally:
        cfg.PRESET_MAC_DINH = shipped_default
        forget_cached_settings()


def basis_points(runtime, path):
    return int(((runtime.get(path) or {}).get('allocation_basis_points')) or 0)


def level_of(runtime):
    return main.current_preset(runtime)


# An install from long ago: settings.json froze that day's defaults (every path at 0,
# mode shadow) and has NO signature, because signatures did not exist back then.
OLD_INSTALL = {
    'context_runtime': {
        'mode': 'shadow',
        'canary': {'allocation_basis_points': 0, 'provider_kinds': ['api']},
        'conversation_state_canary': {'allocation_basis_points': 0},
        'memory_canary': {'allocation_basis_points': 0},
        'lazy_skill_canary': {'allocation_basis_points': 0},
    }
}


def old_install_with(mode=None, full_paths_of=None, chosen=None):
    """A copy of OLD_INSTALL, optionally with a mode, every path of one level fully on,
    and a user signature for the given level."""
    raw = copy.deepcopy(OLD_INSTALL)
    runtime = raw['context_runtime']
    if mode is not None:
        runtime['mode'] = mode
    if full_paths_of is not None:
        for path in cfg.PRESET_DUONG[full_paths_of]['duong']:
            runtime[path] = {'allocation_basis_points': FULL}
    if chosen is not None:
        runtime['preset_choice'] = {'level': chosen, 'source': 'user', 'at': USER_STAMP_AT}
    return raw


# ---- 1. The level table has one home ----
expect(
    'bảng mức nằm ở config, main không chép lại',
    set(cfg.PRESET_DUONG) == set(main.RUNTIME_PRESETS),
)
for level, spec in cfg.PRESET_DUONG.items():
    expect(
        f"mức '{level}': main dùng đúng bảng của config",
        main.RUNTIME_PRESETS[level]['duong'] == spec['duong']
        and main.RUNTIME_PRESETS[level]['mode'] == spec['mode'],
    )
known_paths = main._canary_keys()
for level, spec in cfg.PRESET_DUONG.items():
    for path in spec['duong']:
        expect(f"mức '{level}' trỏ vào đường có thật: {path}", path in known_paths)
expect('mức xuất xưởng phải là một mức có thật', cfg.PRESET_MAC_DINH in cfg.PRESET_DUONG)

# ---- 2. A fresh install gets the shipped default ----
remove_settings_file()
expect(
    'máy mới tinh chạy đúng mức xuất xưởng của bản này',
    level_of(current_runtime()) == cfg.PRESET_MAC_DINH,
)

# ---- 3. An old install must pick up a new default too (the main trap) ----
write_raw_settings(OLD_INSTALL)
runtime = runtime_if_default_were('max')
expect('máy cũ đóng băng mặc định vẫn được nâng lên mức mới', level_of(runtime) == 'max')
expect(
    'công tắc trùm được nâng theo, không để knob xoay mà đèn không sáng',
    runtime.get('mode') == 'canary',
)
for path in cfg.PRESET_DUONG['max']['duong']:
    expect(f"máy cũ: '{path}' đã bật thật", basis_points(runtime, path) == FULL)

write_raw_settings(OLD_INSTALL)
runtime = runtime_if_default_were('saving')
expect(
    'nâng mặc định lên Tối ưu thì máy cũ được đúng ba đường của Tối ưu',
    level_of(runtime) == 'saving',
)
expect('Tối ưu KHÔNG kéo theo đường tắt', basis_points(runtime, 'canary') == 0)

# The REAL shipped default of this build, read through the normal path with nothing
# simulated. It is "max": an old install that never chose a level opens straight into
# Max saving. That is the biggest change of this build compared with every earlier one,
# so one check reads `PRESET_MAC_DINH` as is; flipping it back to "off" while forgetting
# the other places goes red at once.
write_raw_settings(OLD_INSTALL)
expect(
    f"mức xuất xưởng của bản NÀY là '{cfg.PRESET_MAC_DINH}', và máy cũ ăn được nó",
    level_of(current_runtime()) == cfg.PRESET_MAC_DINH,
)
expect('CANARY: bản này xuất xưởng ở mức Siêu tiết kiệm', cfg.PRESET_MAC_DINH == 'max')

# A level that turns no path on has no business with the master switch, which other
# phases (readonly, orchestrator, write) share.
write_raw_settings(old_install_with(mode='off'))
runtime = runtime_if_default_were('off')
expect('mức Tắt không tự kéo công tắc trùm của ai lên', runtime.get('mode') == 'off')

# ---- 4. A signed choice is left alone ----
write_raw_settings(old_install_with(chosen='off'))
runtime = runtime_if_default_were('max')
expect('người đã cố ý chọn Tắt thì bản cập nhật KHÔNG bật lại', level_of(runtime) == 'off')
expect('mode cũng giữ nguyên khi đã có chữ ký', runtime.get('mode') == 'shadow')

write_raw_settings(old_install_with(mode='canary', full_paths_of='saving', chosen='saving'))
runtime = runtime_if_default_were('max')
expect('người đã chọn Tối ưu thì không bị đẩy lên Siêu tiết kiệm', level_of(runtime) == 'saving')

# ---- 5. Defaults only ever raise, never lower ----
# settings.json edited by hand to the top level, with no signature at all.
write_raw_settings(old_install_with(mode='canary', full_paths_of='max'))
runtime = runtime_if_default_were('saving')
expect('máy đang cao hơn mặc định thì không bị hạ xuống', level_of(runtime) == 'max')
expect('đường tắt sửa tay vẫn còn nguyên', basis_points(runtime, 'canary') == FULL)
runtime = runtime_if_default_were('off')
expect('mặc định Tắt cũng không tắt đồ của người ta', level_of(runtime) == 'max')

# Every current level turns its paths fully on, so no level can LOWER anyone and the
# "raise only" rule never gets exercised through settings. Call the function directly
# with a made-up partial level: the day a 30% rollout level appears, this rule is what
# matters, and the test has to be in place before then.
cfg.PRESET_DUONG['_thu_nghiem'] = {'mode': 'shadow', 'duong': {'memory_canary': 3000}}
shipped_default = cfg.PRESET_MAC_DINH
cfg.PRESET_MAC_DINH = '_thu_nghiem'
try:
    fully_on = {
        'context_runtime': {'mode': 'on', 'memory_canary': {'allocation_basis_points': FULL}}
    }
    cfg._ap_muc_mac_dinh(fully_on)
    expect(
        'mức mặc định bật một phần KHÔNG kéo tụt máy đang bật đủ',
        basis_points(fully_on['context_runtime'], 'memory_canary') == FULL,
    )
    expect('mode mạnh hơn mặc định cũng không bị hạ', fully_on['context_runtime']['mode'] == 'on')
    all_off = {
        'context_runtime': {'mode': 'shadow', 'memory_canary': {'allocation_basis_points': 0}}
    }
    cfg._ap_muc_mac_dinh(all_off)
    expect(
        'còn máy đang thấp hơn thì vẫn được nâng lên đúng phần đó',
        basis_points(all_off['context_runtime'], 'memory_canary') == 3000,
    )
finally:
    cfg.PRESET_MAC_DINH = shipped_default
    cfg.PRESET_DUONG.pop('_thu_nghiem', None)


# ---- 6. Every endpoint that changes the level signs it ----
def start_clean():
    """Back to a machine where nobody has chosen anything. Each endpoint is measured
    from a clean slate: run back to back, the signature left by the PREVIOUS endpoint
    would still be there and an endpoint that forgot to sign would pass anyway."""
    remove_settings_file()


def signature():
    return current_runtime().get('preset_choice') or {}


async def check_endpoints_sign():
    start_clean()
    expect('nền sạch thì chưa có chữ ký nào', signature().get('source') != 'user')

    result = await main.runtime_preset_set(level='saving')
    expect('bấm mức → ok', isinstance(result, dict) and result.get('ok'))
    stamp = signature()
    expect('bấm mức để lại chữ ký', stamp.get('source') == 'user')
    expect('chữ ký nhớ đúng mức đã bấm', stamp.get('level') == 'saving')
    expect('chữ ký có mốc thời gian', bool(stamp.get('at')))

    # Once clicked, later updates may not raise it, not even to a higher level.
    runtime = runtime_if_default_were('max')
    expect('sau khi bấm, mặc định mới không đụng vào nữa', level_of(runtime) == 'saving')

    # Master switch: dropping it to shadow means "turn it all off" and deserves the same
    # respect as clicking Off.
    #
    # Measured as "UNCHANGED since right after signing" rather than against a hard-coded
    # 0. A clean slate stopped being all zeros once the shipped default became a real
    # level, and a fixture pinned to 0 would go red the moment the default changed while
    # the thing it means to check (updates leave signed configs alone) still holds. That
    # exact trap already bit test_cauhinh_cu_khong_ket once.
    start_clean()
    await main.runtime_mode_set(mode='shadow')
    expect('đổi công tắc trùm cũng ký tên', signature().get('source') == 'user')
    memory_before = basis_points(current_runtime(), 'memory_canary')
    runtime = runtime_if_default_were('max')
    expect(
        'hạ mode về shadow rồi thì cập nhật không kéo lên lại',
        runtime.get('mode') == 'shadow' and basis_points(runtime, 'memory_canary') == memory_before,
    )

    # Hand-tuning one path under Advanced is an opinion of its own too.
    start_clean()
    result = await main.runtime_canary_set(
        path='memory_canary', allocation_basis_points=5000, allow_inert=True
    )
    expect('chỉnh tay một đường → ok', isinstance(result, dict) and result.get('ok'))
    expect('chỉnh tay một đường cũng ký tên', signature().get('source') == 'user')
    canary_before = basis_points(current_runtime(), 'canary')
    runtime = runtime_if_default_were('max')
    expect(
        'cấu hình chỉnh tay không bị cập nhật ghi đè',
        basis_points(runtime, 'memory_canary') == 5000
        and basis_points(runtime, 'canary') == canary_before,
    )


asyncio.run(check_endpoints_sign())

# ---- 7. The user must SEE whether the level is the default or their own choice ----
# The level picker lives at the top of the Usage page (it used to be its own rail page).
usage_js = (ROOT / 'dashboard' / 'usage.js').read_text(encoding='utf-8')
expect('giao diện đọc nguồn của mức đang chạy', 'd.tu_chon' in usage_js)
# Dashboard wording moved into the i18n dictionary and the .js only calls
# window.t("key"), so both halves are checked: usage.js uses the key, and vi.json holds
# the right sentence under it.
vi_strings = json.loads((ROOT / 'dashboard' / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
not_chosen_text = vi_strings.get('usage.muc.chua_chon', '')
expect(
    'giao diện nói rõ khi mức chỉ là mặc định',
    'usage.muc.chua_chon' in usage_js
    and 'mặc định của bản này' in not_chosen_text
    and 'chưa tự chọn bao giờ' in not_chosen_text,
)
main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
expect(
    'máy chủ trả nguồn của mức cho giao diện',
    '"tu_chon"' in main_src and '"preset_nguon"' in main_src,
)

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_muc_mac_dinh: tất cả pass')
