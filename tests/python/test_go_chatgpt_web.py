"""The `chatgpt-web` model is REMOVED for good, and its current users are not left stranded.

Run with: python tests/run.py go_chatgpt_web

Why it went: this model drove a browser into chatgpt.com, and since Naota runs on rented servers
Cloudflare blocks it by IP. The owner pointed at two projects doing the same job for comparison
(`miuuyy/codex-chatgpt-web`, `XiaoDuoYa/codex-with-chatgpt`): BOTH run the browser on the user's
own machine, and neither has a way past Cloudflare from a server. Decision: remove it.

Removing a model hides three traps, and this file locks all three:

  1. **People who picked it.** Their settings still say `chatgpt-web` and the saved model catalog
     still lists it. If `_codex_safe_model` accepted it, Codex would get `-m chatgpt-web` and every
     chat turn would fail. The Codex branch already HEALS itself (switches to a real model, saves
     the setting, reports one line); the function only has to return a DIFFERENT model.
  2. **Junk on disk.** The "browser driving library" button used to install about 140 MB into the
     state folder. Dropping the button without cleaning up leaves that junk forever, with no
     button left to remove it.
  3. **Leftovers.** A route, an import or a UI block still pointing at deleted code is a bug
     waiting for its day.
"""

from _paths import ROOT, SERVER, moi_route  # noqa: E402,F401
import importlib.util
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-gocgw-')

import config as cfg  # noqa: E402
import main  # noqa: E402
import optional_tools as ot  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


def read_repo(relative):
    return (ROOT / relative).read_text(encoding='utf-8')


# Part 1: whoever picked chatgpt-web lands on a REAL Codex model.


def save_codex_catalog(models):
    settings = cfg.read_settings()
    settings.setdefault('model', {}).setdefault('catalog', {})['openai-oauth'] = models
    cfg.write_settings(settings)


safe_model = main._codex_safe_model

# The worst case, and the real one: a catalog saved by an old version STILL lists `chatgpt-web`
# (old versions appended it to the Codex list and saved that).
save_codex_catalog(['gpt-5.5', 'gpt-5-codex', 'chatgpt-web'])
check(
    'picking chatgpt-web switches to a real Codex model',
    safe_model('chatgpt-web') == 'gpt-5.5',
    safe_model('chatgpt-web'),
)
check(
    'odd casing or stray spaces do not let it through either',
    safe_model('  chatgpt-web ') != 'chatgpt-web',
)
check('an ordinary Codex model is kept as is', safe_model('gpt-5-codex') == 'gpt-5-codex')

# CANARY: the catalog holds nothing but chatgpt-web (a machine without Codex CLI). The old code
# took `cat[0]` and handed chatgpt-web straight back to Codex; it must be empty so Codex picks its
# own default.
save_codex_catalog(['chatgpt-web'])
check(
    'CANARY: a catalog with only the removed model gives empty, never the model itself',
    safe_model('chatgpt-web') == '',
    safe_model('chatgpt-web'),
)

save_codex_catalog([])
check('an empty catalog gives empty', safe_model('chatgpt-web') == '')

check(
    'a constant lists the removed models together with a reason', 'chatgpt-web' in main._MODEL_DA_GO
)

# Both the dashboard and Telegram Codex branches must heal when the model changes, not just one.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'the Codex branch still heals the saved model (dashboard + Telegram)',
    main_source.count('_set_main_model(settings, "openai-oauth", model)') >= 2,
)


# Part 2: cleaning up the installed playwright library.
driver_dir = ot.PYLIBS_DIR / 'playwright' / 'driver'
driver_dir.mkdir(parents=True, exist_ok=True)
(driver_dir / 'node').write_text('x', encoding='utf-8')
check('an old folder is removed and reported as removed', ot.don_thu_vien_cu() is True)
check('the old folder is gone', not ot.PYLIBS_DIR.exists())
check(
    'a second run finds nothing, does not raise, reports nothing removed',
    ot.don_thu_vien_cu() is False,
)

tools_route = (SERVER / 'routes' / 'tools.py').read_text(encoding='utf-8')
check(
    'cleanup runs at startup on its own thread (the server does not wait)',
    'optional_tools.don_thu_vien_cu' in tools_route and 'threading.Thread' in tools_route,
)

# The offline ear was added later as a second tool; what matters here is that the removed library
# stays gone.
tool_ids = [entry['id'] for entry in ot.danh_sach()]
check(
    'the Tools page no longer lists the ChatGPT Web library',
    'browser' in tool_ids and 'pylib-playwright' not in tool_ids,
)
check(
    'that library can no longer be installed', ot.bat_dau_cai('pylib-playwright').get('ok') is False
)
check(
    'the browser is back to the light --only-shell build (enough for Playwright MCP)',
    '--only-shell' in ot._lenh_cai('browser')[0],
)


# Part 3: no leftovers.
for module_name in ('web_transport', 'web_engine', 'web_state', 'web_tool_protocol'):
    check(
        f'module {module_name} is deleted',
        not (SERVER / f'{module_name}.py').exists()
        and importlib.util.find_spec(module_name) is None,
    )

# `moi_route` walks sub-routers RECURSIVELY. Reading `main.app.routes` directly only shows the
# outer layer (fastapi 0.141 wraps each include_router), and a "this route must be GONE" check
# would pass for the wrong reason.
route_paths = {getattr(route, 'path', '') for route in moi_route(main.app)}
web_chat_paths = sorted(path for path in route_paths if path.startswith('/web-chat'))
check('no /web-chat route is left', not web_chat_paths, web_chat_paths)
for leftover in (
    'la_model_web',
    'MODEL_WEB',
    '_web_bat',
    '_dung_web_engine',
    '_model_codex_thay_the',
    'web_transport',
    'web_engine',
    'web_state',
):
    check(f'main.py no longer mentions {leftover}', leftover not in main_source)

console_js = read_repo('dashboard/console.js')
check(
    'the dashboard no longer has the ChatGPT Web block',
    'veThreChatGPTWeb' not in console_js
    and '/web-chat' not in console_js
    and 'webChatBox' not in console_js,
)

check(
    'the Docker image no longer installs xvfb (only ChatGPT Web needed it)',
    'xvfb' not in read_repo('Dockerfile'),
)

for doc_path in ('docs/16-cau-hinh-env.md', 'docs/en/16-env-configuration.md'):
    check(
        f'{doc_path} no longer has NAOTA_ENABLE_WEB_CHAT',
        'NAOTA_ENABLE_WEB_CHAT' not in read_repo(doc_path),
    )
check('the old how-to document is deleted', not (ROOT / 'docs' / '29-chatgpt-web.md').exists())

# main.py holds a regex that DELIBERATELY matches long dash characters in user content. That is
# detection code, not written text, so exactly that string is removed before looking.
DASH_DETECTOR = '[-\u2013\u2014]'
for source_path in (
    'tests/python/test_go_chatgpt_web.py',
    'server/optional_tools.py',
    'server/main.py',
    'server/routes/tools.py',
    'server/sessions.py',
):
    text = read_repo(source_path).replace(DASH_DETECTOR, '')
    check(
        f'{source_path} uses no long dashes (CLAUDE.md rule)',
        '\u2014' not in text and '\u2013' not in text,
    )

print()
if failed_checks:
    print(f'THẤT BẠI {len(failed_checks)}: {failed_checks}')
    sys.exit(1)
print('OK - test_go_chatgpt_web: tất cả pass')
