"""Server-side text follows the interface language of the DEVICE making the request.

    python tests/run.py chu_theo_thiet_bi

`ui_lang` in settings is one value for the whole machine, but the interface
language belongs to each browser. So the dashboard sets a `naota_lang` cookie, a
middleware attaches it to the request, and `localefmt.chu()` picks the matching
wording. Three things here break easily and are guarded:
  - a third language falling back to Vietnamese instead of English;
  - a request without the cookie (Telegram, scripts, older tests) being switched
    to English;
  - the middleware being removed or mounted in the wrong place, so the cookie
    never reaches the endpoint.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-chu-'))
import lang_registry  # noqa: E402
import localefmt  # noqa: E402

_failed_names = []


def check(name, cond, detail='') -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + ('' if cond else f'  [{detail}]'))
    if not cond:
        _failed_names.append(name)


@contextmanager
def request_language(code):
    """Act as if the current request carried the cookie naota_lang=<code>."""
    token = localefmt.dat_ngon_ngu_yeu_cau(code)
    try:
        yield
    finally:
        localefmt.bo_ngon_ngu_yeu_cau(token)


# Picking a translation out of a {language: text} map.
GREETINGS = {'vi': 'Xin chào', 'en': 'Hello'}
pick = lang_registry.chon_ban_dich
check('pick translation: exact language', pick('vi', GREETINGS) == 'Xin chào')
check('pick translation: a full tag (en-US) still matches', pick('en-US', GREETINGS) == 'Hello')
check('pick translation: a language with no text -> English', pick('ja', GREETINGS) == 'Hello')
check(
    'pick translation: no English either -> whatever is there, never empty',
    pick('ja', {'vi': 'Chỉ có tiếng Việt'}) == 'Chỉ có tiếng Việt',
)

# No cookie keeps the old behaviour (the machine's ui_lang, Vietnamese by
# default). Hundreds of older tests look for Vietnamese text and Telegram must
# not change language, so this is the line that keeps them stable.
check('no cookie -> the machine default', localefmt.chu('Đã lưu', 'Saved') == 'Đã lưu')

with request_language('en'):
    check('cookie en -> English', localefmt.chu('Đã lưu', 'Saved') == 'Saved')
    check(
        'placeholders are filled in',
        localefmt.chu('Đã lưu {n} mục', 'Saved {n} items', n=3) == 'Saved 3 items',
    )
    check(
        'braces with no values passed are left as they are',
        localefmt.chu('{a}', '{json}') == '{json}',
    )
    check(
        'a missing value returns the raw text instead of raising',
        localefmt.chu('{n} mục', '{n} items') == '{n} items',
    )
check('after the cookie is gone, back to the default', localefmt.chu('Đã lưu', 'Saved') == 'Đã lưu')

with request_language('rác'):
    check(
        'a garbage cookie counts as no cookie',
        localefmt.ngon_ngu_giao_dien() == lang_registry.MAC_DINH,
    )

# Through the real app, so the middleware and the cookie are exercised together.
try:
    from fastapi.testclient import TestClient
    import main

    probe_path = '/__test_chu'
    if not [route for route in main.app.routes if getattr(route, 'path', '') == probe_path]:

        @main.app.get(probe_path)
        def _test_chu():
            return {'chu': localefmt.chu('Xin chào', 'Hello')}

    client = TestClient(main.app, base_url='http://localhost')

    def probe_text():
        return client.get(probe_path).json().get('chu')

    check('app: no cookie -> Vietnamese', probe_text() == 'Xin chào')
    client.cookies.set('naota_lang', 'en')
    check('app: cookie naota_lang=en -> English', probe_text() == 'Hello')
    client.cookies.set('naota_lang', 'vi')
    check('app: cookie naota_lang=vi -> Vietnamese', probe_text() == 'Xin chào')

    # Where ui_lang came from: written by the dashboard from the browser's
    # language is "tu_dong", picked by a person is "chon". Other devices only
    # adopt a value someone CHOSE (console.js); otherwise the first visitor would
    # set the language for everybody.
    def save_locale(payload):
        client.post('/settings', data={'section': 'locale', 'data': payload})
        return client.get('/settings').json()['locale']

    locale = save_locale('{"ui_lang":"en","tu_dong":true}')
    check(
        'app: ui_lang written automatically -> source tu_dong',
        locale.get('ui_lang') == 'en' and locale.get('ui_lang_nguon') == 'tu_dong',
        locale,
    )
    locale = save_locale('{"ui_lang":"vi"}')
    check(
        'app: ui_lang picked by a person -> source chon',
        locale.get('ui_lang') == 'vi' and locale.get('ui_lang_nguon') == 'chon',
        locale,
    )
except Exception as exc:  # noqa: BLE001
    check('app: main loads so the middleware can be tried', False, f'{type(exc).__name__}: {exc}')

import glob  # noqa: E402
import fastyaml  # noqa: E402
import plugins_host  # noqa: E402


def has_english_listing(manifest_path):
    manifest = fastyaml.safe_load(open(manifest_path, encoding='utf-8').read()) or {}
    return manifest.get('name_en') and manifest.get('description_en')


bundled_manifests = glob.glob(str(ROOT / 'system' / 'plugins' / '*' / 'plugin.yaml'))
untranslated = [path for path in bundled_manifests if not has_english_listing(path)]
check(
    'every plugin shipped with the app has name_en and description_en',
    not untranslated,
    untranslated[:3],
)

clock_meta = {'name': 'Thời gian & ngày', 'name_en': 'Date & time'}
localized = plugins_host._theo_ngon_ngu
check(
    'plugin: no cookie -> original name',
    localized(clock_meta, 'name', clock_meta['name']) == 'Thời gian & ngày',
)
with request_language('en'):
    check(
        'plugin: cookie en -> name_en',
        localized(clock_meta, 'name', clock_meta['name']) == 'Date & time',
    )
    check(
        'plugin: no translation -> original name',
        localized({'name': 'X'}, 'name', 'X') == 'X',
    )

print()
if _failed_names:
    print(f'THẤT BẠI {len(_failed_names)}: {_failed_names}')
    sys.exit(1)
print('OK - test_chu_theo_thiet_bi: tất cả pass')
