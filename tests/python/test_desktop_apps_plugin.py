"""The desktop-apps plugin: open, close and list apps on the machine Naota runs on.

    python tests/run.py desktop_apps

Nothing real is opened: the four system hooks (_scan_installed, _list_running, _launch, _kill)
are swapped for fakes that record their calls. Pinned down here:
  1. Fuzzy matching: Vietnamese and English aliases, accents ignored, an exact hit beats a partial
     one, and below the threshold nothing is opened on a guess.
  2. Inside Docker, check_fn returns a reason (the tool is blocked with that sentence, not
     silently).
  3. Opening: URLs go straight through; absolute paths outside home and outside the brain are
     refused; a matched app calls _launch with the right target.
  4. Closing: match the process image, then the window title; system processes are never closed;
     a polite close that leaves the app running says so and suggests force; force=true calls
     _kill with force.
  5. Manifest: enabled, three tools, each at its own min_mode (list readonly, open safe, close
     full).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-dapps-')

import plugins_host  # noqa: E402
import deploy_info  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def load_plugin():
    plugin_file = ROOT / 'system' / 'plugins' / 'desktop-apps' / 'plugin.py'
    spec = importlib.util.spec_from_file_location('desktop_apps_plugin', plugin_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


apps = load_plugin()

# Fakes for the four system hooks.
INSTALLED = [
    {'name': name, 'path': f'C:/sm/{name}.lnk'}
    for name in (
        'Google Chrome',
        'Microsoft Edge',
        'Excel',
        'Word',
        'WordPad',
        'Visual Studio Code',
        'Zalo',
        'Antigravity',
    )
]
RUNNING = [
    {'image': 'chrome.exe', 'pid': '1', 'title': 'YouTube - Google Chrome'},
    {'image': 'chrome.exe', 'pid': '2', 'title': ''},
    {'image': 'EXCEL.EXE', 'pid': '3', 'title': 'Doanh thu T9.xlsx - Excel'},
    {'image': 'explorer.exe', 'pid': '4', 'title': 'Tải xuống'},
    {'image': 'sublime_text.exe', 'pid': '5', 'title': 'bài viết.md - Sublime Text'},
    {'image': 'python.exe', 'pid': '6', 'title': ''},
]
launches = []
kills = []
machine = {'running': list(RUNNING)}


def without_chrome():
    return [proc for proc in RUNNING if proc['image'] != 'chrome.exe']


def fake_launch(target, kind):
    launches.append((target, kind))
    return ''


def fake_kill(image, force):
    kills.append((image, force))
    # A forced kill always works; politely only Sublime actually quits.
    if force or image == 'sublime_text.exe':
        machine['running'] = [
            proc for proc in machine['running'] if proc['image'].lower() != image.lower()
        ]
    return ''


apps._scan_installed = lambda: list(INSTALLED)
apps._CACHE['t'] = 0.0
apps._list_running = lambda: list(machine['running'])
apps._launch = fake_launch
apps._kill = fake_kill
apps.time.sleep = lambda seconds: None  # the polite close waits 1.5 s; skip it in tests


class FakeContext:
    vault_root = str(Path(tempfile.mkdtemp(prefix='naota-brain-')))


ctx = FakeContext()


def open_app(name, **extra):
    return apps._open({'name': name, **extra}, ctx)


def close_app(name, **extra):
    return apps._close({'name': name, **extra}, ctx)


# Part 1: fuzzy matching.
app_names = [entry['name'] for entry in INSTALLED]


def best(query, names=app_names):
    return apps.best_match(query, names)[0]


check("match: 'chrome' -> Google Chrome", best('chrome') == 'Google Chrome')
check(
    "match: 'trình duyệt' -> a browser",
    best('trình duyệt') in ('Google Chrome', 'Microsoft Edge'),
)
check("match: 'word' -> Word, not WordPad", best('word') == 'Word')
check("match: 'vscode' -> Visual Studio Code", best('vscode') == 'Visual Studio Code')
check("match: 'Antigraviti' (typo) still finds Antigravity", best('Antigraviti') == 'Antigravity')
check("match: 'photoshop' is not installed -> empty", best('photoshop') == '')
check(
    'khong_dau: accents dropped, đ->d, spaces collapsed',
    apps.khong_dau('  Máy  Tính Đặc biệt ') == 'may tinh dac biet',
)

# Part 2: Docker blocks the plugin.
real_deploy_mode = deploy_info.deploy_mode
deploy_info.deploy_mode = lambda: 'docker'
reason = apps.check_ready()
check(
    'docker: check_fn returns a reason mentioning the server',
    isinstance(reason, str) and 'máy chủ' in reason,
)
deploy_info.deploy_mode = lambda: 'windows'
# CI runs on a headless Linux box: fake DISPLAY so the "Linux without DISPLAY" branch stays out.
saved_display = os.environ.get('DISPLAY')
os.environ['DISPLAY'] = ':0'
check('windows with a screen: check_fn returns None', apps.check_ready() is None)
if saved_display is None:
    del os.environ['DISPLAY']
else:
    os.environ['DISPLAY'] = saved_display
deploy_info.deploy_mode = real_deploy_mode

# Part 3: opening.
result = open_app('https://youtube.com')
check(
    'open URL: _launch kind=url, and no claim that it is on screen',
    launches[-1] == ('https://youtube.com', 'url') and result.startswith('[unverified]'),
)


# An app that is not running yet is watched until a new process answers for it.
def launch_then_show_up(target, kind):
    launches.append((target, kind))
    machine['running'] = machine['running'] + [
        {'image': 'chrome.exe', 'pid': '99', 'title': 'New Tab - Google Chrome'}
    ]
    return ''


machine['running'] = without_chrome()
apps._launch = launch_then_show_up
result = open_app('chrome')
check('open app: _launch gets the shortcut path', launches[-1][0] == 'C:/sm/Google Chrome.lnk')
check(
    'open app: a new process appears -> [done] naming the app',
    result.startswith('[done]') and 'Google Chrome' in result,
)
apps._launch = fake_launch
machine['running'] = without_chrome()
result = open_app('zalo')
check(
    'open app: no process shows up -> [unverified], told not to claim it opened',
    result.startswith('[unverified]') and 'Đừng nói là đã mở' in result,
)

# Already running with a window: brought to the front, not launched again.
machine['running'] = list(RUNNING)
raised_images = []


def raise_and_confirm(entry, running):
    raised_images.append(entry['image'])
    return True, True


apps._raise_window = raise_and_confirm
launches_before = len(launches)
result = open_app('chrome')
check(
    'app already running: its window is raised, no second copy is opened',
    raised_images == ['chrome.exe']
    and len(launches) == launches_before
    and result.startswith('[done]'),
)
apps._raise_window = lambda entry, running: (True, False)
result = open_app('chrome')
check(
    'raised but could not be read back -> [unverified]',
    result.startswith('[unverified]') and len(launches) == launches_before,
)
apps._raise_window = lambda entry, running: (False, False)
result = open_app('chrome')
check(
    'cannot be raised (app sits in the tray) -> falls back to launching',
    len(launches) == launches_before + 1,
)
machine['running'] = list(RUNNING)
result = open_app('photoshop')
check(
    'opening a missing app: ERROR [failed] plus a hint to call list',
    result.startswith('ERROR: [failed]') and 'naota_app_list' in result,
)
result = open_app('zallo app')
check(
    'a close but uncertain name: [ask], nothing opened on a guess',
    result.startswith('[ask]') and 'Zalo' in result,
)

launches_before = len(launches)


def existing_path_outside_home():
    """An absolute path that EXISTS and lies outside both home and the brain."""
    for candidate in (Path(os.environ.get('SystemRoot', 'C:/Windows')), Path('/etc'), Path('/usr')):
        if not candidate.exists():
            continue
        try:
            candidate.resolve().relative_to(Path.home().resolve())
        except ValueError:
            return candidate
    return None


outside = existing_path_outside_home()
if outside is not None:
    result = open_app(str(outside))
    check(
        'opening a path outside home/brain: refused, no _launch',
        result.startswith('ERROR') and len(launches) == launches_before,
    )
brain_file = Path(ctx.vault_root) / 'bao-cao.md'
brain_file.write_text('x', encoding='utf-8')
result = open_app(str(brain_file))
check(
    'opening a file inside the brain: allowed, kind=path',
    launches[-1][1] == 'path' and result.startswith('[unverified]'),
)
launches_before = len(launches)
EXECUTABLE_SUFFIXES = ('.bat', '.cmd', '.ps1', '.exe', '.vbs', '.lnk', '.sh', '.command')
for suffix in EXECUTABLE_SUFFIXES:
    script = Path(ctx.vault_root) / f'chay{suffix}'
    script.write_text('echo x', encoding='utf-8')
    result = open_app(str(script))
    check(
        f'CANARY: a runnable {suffix} file in the brain is NOT opened (an auto turn may have just written it)',
        result.startswith('ERROR') and len(launches) == launches_before,
    )
check('opening without a name: ERROR', open_app('').startswith('ERROR'))

# Part 4: closing.
CLOSE_TARGETS = (
    ('chrome', "close: 'chrome' -> chrome.exe", 'chrome.exe'),
    ('excel', "close: 'excel' -> EXCEL.EXE (case-insensitive)", 'EXCEL.EXE'),
    ('sublime', "close: matched by title/image 'sublime'", 'sublime_text.exe'),
    ('bài viết', 'close: matched by a Vietnamese window title', 'sublime_text.exe'),
)
for query, label, image in CLOSE_TARGETS:
    found, _ = apps.resolve_close(query, RUNNING)
    check(label, found == image)
found, reason = apps.resolve_close('explorer', RUNNING)
check('close: explorer is a system process -> refused', found == '' and 'hệ thống' in reason)
found, reason = apps.resolve_close('python', RUNNING)
check('close: python (Naota itself) -> refused', found == '')
found, reason = apps.resolve_close('photoshop', RUNNING)
check(
    'close: not running -> the reason points to naota_app_list',
    found == '' and 'naota_app_list' in reason,
)

result = close_app('chrome')
check('polite close: _kill with force=False', kills[-1] == ('chrome.exe', False))
check(
    'polite close and still running: [unverified], suggests force',
    result.startswith('[unverified]') and 'force=true' in result and 'vẫn đang chạy' in result,
)
result = close_app('chrome', force=True)
check('forced close: _kill with force=True', kills[-1] == ('chrome.exe', True))
check(
    'forced close: read back as gone -> [done]',
    result.startswith('[done] Đã đóng') and 'ép tắt' in result,
)
result = close_app('sublime')
check(
    'polite close that really quits: [done]',
    result.startswith('[done] Đã đóng sublime_text.exe'),
)
machine['running'] = list(RUNNING)
apps._kill = lambda image, force: ''  # the OS refuses: the process outlives even a forced kill
result = close_app('excel', force=True)
check(
    'forced close but still running -> ERROR [failed], never reported as closed',
    result.startswith('ERROR: [failed]') and 'vẫn đang chạy' in result,
)
apps._kill = fake_kill
result = close_app('explorer')
check(
    'closing explorer through the handler: ERROR, no _kill',
    result.startswith('ERROR') and kills[-1][0] != 'explorer.exe',
)

# Part 4b: short names must match exactly.
check("'wp' does not fuzzy-match wps.exe", best('wp', ['WPS Office', 'WhatsApp']) == '')
check("'cmd' (a short alias) still matches cmd exactly", best('cmd', ['cmd', 'cmdkey']) == 'cmd')
with_wps = RUNNING + [{'image': 'wps.exe', 'pid': '7', 'title': 'WPS Office'}]
found, _ = apps.resolve_close('wp', with_wps)
check("closing 'wp' does not close wps.exe by mistake", found == '')
IMAGE_PAIRS = (
    ('Visual Studio Code', 'Code.exe'),
    ('Microsoft Edge', 'msedge.exe'),
    ('Google Chrome', 'chrome.exe'),
)
for app_name, image in IMAGE_PAIRS:
    check(f'image_matches: {app_name} -> {image}', apps.image_matches(app_name, image))
check('image_matches: Zalo does not match chrome.exe', not apps.image_matches('Zalo', 'chrome.exe'))
check(
    'the tool description says [unverified] must never be reported as done',
    '[unverified]' in apps.OUTCOME_RULE and 'KHÔNG BAO GIỜ' in apps.OUTCOME_RULE,
)

# Part 5: listing.
machine['running'] = list(RUNNING)  # the close tests above "quit" chrome in the fake list
filtered = json.loads(apps._list({'filter': 'chrome'}, ctx))
check('list filtered: installed has only Chrome', filtered['installed'] == ['Google Chrome'])
everything = json.loads(apps._list({}, ctx))
check(
    'list: running is grouped by image, with titles',
    any(row['image'] == 'chrome.exe' and row['windows'] == 2 for row in everything['running']),
)

# Part 6: the manifest as plugins_host sees it.
described = {entry['slug']: entry for entry in plugins_host.describe(None)}
plugin_info = described.get('desktop-apps', {})
check('manifest: slug desktop-apps present and enabled', plugin_info.get('enabled') is True)
check(
    'manifest: loads without error',
    plugin_info.get('loaded') is True and not described['desktop-apps']['error'],
)
tools, route = plugins_host.plugin_tools('full', None)
modes = {
    tool['fn']: route[tool['fn']]['required_mode']
    for tool in tools
    if tool['fn'].startswith('naota_app_')
}
check(
    'permission levels: list readonly, open safe, close full',
    modes == {'naota_app_list': 'readonly', 'naota_app_open': 'safe', 'naota_app_close': 'full'},
)
_, suggest_route = plugins_host.plugin_tools('suggest', None)
blocked = asyncio.run(suggest_route['naota_app_open']['call']({'name': 'chrome'}))
check(
    'suggest mode: opening an app is blocked in code',
    blocked.startswith('ERROR') and 'mức quyền' in blocked,
)

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - desktop-apps')
