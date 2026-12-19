"""Interface language after an upgrade: a fresh install follows the browser, an old one stays Vietnamese.

    python tests/run.py ui_lang_ban_cu      (no network)

`locale.ui_lang` defaults to "" (nothing picked yet) so the dashboard can guess from the
browser and store the result. The catch: installs older than the locale block have a
settings.json without that key. Reading "" there would quietly switch a Vietnamese owner whose
browser happens to be in English over to the English interface.
"""

from _paths import SERVER  # noqa: F401  - puts server/ on sys.path
import json
import os
import sys
import tempfile
from pathlib import Path

state_dir = Path(tempfile.mkdtemp(prefix='naota-uilang-'))
os.environ['NAOTA_STATE_DIR'] = str(state_dir)
import config  # noqa: E402

config.SETTINGS_PATH = state_dir / 'settings.json'
failures = []


def check(label, passed):
    print(f'{"ok  " if passed else "FAIL"} {label}')
    if not passed:
        failures.append(label)


def stored_ui_lang():
    """Drop the settings cache and read locale.ui_lang the way the server would."""
    config._SETTINGS_CACHE['sig'] = None
    return (config.read_settings().get('locale') or {}).get('ui_lang')


def ui_lang_for(settings_on_disk):
    """Put `settings_on_disk` in place (None means no file at all) and read the language."""
    if settings_on_disk is not None:
        config.SETTINGS_PATH.write_text(json.dumps(settings_on_disk), encoding='utf-8')
        return stored_ui_lang()
    config.SETTINGS_PATH.unlink(missing_ok=True)
    return stored_ui_lang()


CASES = [
    ('máy mới tinh (chưa có settings.json) -> rỗng, để dashboard đoán', None, ''),
    (
        'máy cũ có settings.json nhưng chưa từng có khối locale -> vi',
        {'workspace_name': 'Shop', 'setup_done': True},
        'vi',
    ),
    ('máy cũ có locale mà thiếu ui_lang -> vi', {'locale': {'tz': 'Asia/Ho_Chi_Minh'}}, 'vi'),
    ('máy đã lưu en -> giữ en', {'locale': {'ui_lang': 'en'}}, 'en'),
    (
        'máy cài (đã ghi ui_lang rỗng) -> vẫn rỗng, chưa ai chọn',
        {'setup_done': True, 'locale': {'ui_lang': ''}},
        '',
    ),
]
for label, on_disk, expected in CASES:
    check(label, ui_lang_for(on_disk) == expected)

# Saving through write_settings must not turn an inferred value into something else, and the
# very first save on a fresh install has to keep the "nothing picked" state.
ui_lang_for(None)
fresh_settings = config.read_settings()
config.write_settings(fresh_settings)
check('máy mới ghi settings lần đầu -> ui_lang vẫn rỗng', stored_ui_lang() == '')

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_ui_lang_ban_cu: tất cả pass')
