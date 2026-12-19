"""Newer Claude Code and Codex releases on npm: shown on the card, installed with one press, and
installed by themselves when the page opens.

    python tests/run.py cli_update_check

Reported by a user: the ChatGPT card said "0 model, Codex is probably too old, run npm i -g
@openai/codex@latest" without offering a button, and the Claude Code card could only update
blindly once a day. The Models page now calls GET /cli/updates as it opens, which compares the
installed version with npm's `latest`; with the switch on, the server updates straight away (once
per new release, never in a loop). Codex gains an update button and a switch like Claude Code's.
"""

from _paths import ROOT, SERVER
import json
import os
import re
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-cli-upd-')

import claude_cli  # noqa: E402
import claude_update  # noqa: E402
import cli_updates  # noqa: E402
import codex_update  # noqa: E402
import deploy_info  # noqa: E402
import npm_latest  # noqa: E402

failures = []
CODEX_LATEST = '0.174.0'


def check(name, cond, extra=''):
    detail = ('  [' + str(extra) + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


def check_npm_latest():
    # The registry answer is remembered for a while, and a failed look gives "" without raising.
    real_fetch = npm_latest._fetch
    asked = []

    def registry(package):
        asked.append(package)
        return '1.2.3'

    def offline(package):
        raise OSError('offline')

    npm_latest._fetch = registry
    try:
        check('latest reads the registry', npm_latest.latest('@x/y', now=1000.0) == '1.2.3')
        npm_latest.latest('@x/y', now=1060.0)
        check('a second look within minutes is not a second request', asked == ['@x/y'], asked)
        npm_latest.latest('@x/y', fresh=True, now=1061.0)
        check('fresh asks again', len(asked) == 2, asked)
        npm_latest._fetch = offline
        check("offline gives '' instead of an error", npm_latest.latest('@a/b', now=5000.0) == '')
    finally:
        npm_latest._fetch = real_fetch


def check_page_open_rule():
    newer = cli_updates.newer
    check('newer: 0.153.4 < 0.174.0', newer('0.153.4', CODEX_LATEST))
    check('not newer when equal', not newer(CODEX_LATEST, CODEX_LATEST))
    check('not newer when npm could not be read', not newer('0.153.4', ''))
    found = {'auto': True, 'can_update': True, 'newer': True, 'latest': CODEX_LATEST}
    at = 100000.0
    due = cli_updates.auto_due
    check('switch on + newer + no recent try = update now', due(found, {}, at))
    check('switch off = never by itself', not due(dict(found, auto=False), {}, at))
    check('Docker Claude (cannot update) = never', not due(dict(found, can_update=False), {}, at))
    check('a try a few minutes ago = wait', not due(found, {'ts': at - 60}, at))
    same_release_failed = {'ts': at - 7200, 'for_latest': CODEX_LATEST, 'ok': False}
    check(
        'CANARY: the same version already tried = no loop on every page open',
        not due(found, same_release_failed, at),
    )
    older_release_tried = {'ts': at - 7200, 'for_latest': '0.170.0'}
    check('a newer release than the one tried = try again', due(found, older_release_tried, at))


class FakeCodexInstall:
    """Plays `codex --version` and the installer; each install that exits 0 moves the version."""

    def __init__(self, before, after, outcomes):
        self.current = before
        self.after = after
        self.outcomes = list(outcomes)
        self.commands = []

    def run(self, cmd):
        self.commands.append(cmd)
        code, output = self.outcomes.pop(0)
        if code == 0:
            self.current = self.after
        return code, output

    def version(self, path):
        if not self.current:
            return None
        return tuple(int(part) for part in self.current.split('.'))


def install_with(before, after, outcomes, reason='manual'):
    """Wire a fake into codex_update and run one update toward CODEX_LATEST."""
    fake = FakeCodexInstall(before, after, outcomes)
    codex_update._run = fake.run
    claude_cli._codex_version = fake.version
    return fake, codex_update.update(reason, CODEX_LATEST)


def check_codex_install_paths():
    fake, result = install_with('0.153.4', CODEX_LATEST, [(0, 'added 1 package')])
    check(
        'update moves the version and says so',
        result.get('ok')
        and result.get('changed')
        and (result['from'], result['to']) == ('0.153.4', CODEX_LATEST),
        result,
    )
    check(
        'npm install -g @openai/codex@latest',
        fake.commands[0] == ['npm', 'install', '-g', '@openai/codex@latest'],
        fake.commands,
    )
    saved_state = codex_update.read_state()
    check(
        'the try is kept, with the version it aimed at',
        saved_state.get('for_latest') == CODEX_LATEST and saved_state.get('ts'),
    )
    check('just tried = not due for the daily pass', not codex_update.due())

    if os.name != 'nt':
        no_access = (243, 'npm error code EACCES\nnpm error A complete log of this run')
        fake, result = install_with(
            '0.153.4', CODEX_LATEST, [no_access, (0, 'added 1 package')], reason='page_open'
        )
        check(
            'CANARY: no write access to the global npm folder = install into ~/.local instead',
            result.get('ok')
            and len(fake.commands) == 2
            and '--prefix' in fake.commands[1]
            and str(codex_update.user_prefix()) in fake.commands[1],
            fake.commands,
        )

    deploy_info.deploy_mode = lambda: 'docker'
    fake, result = install_with('0.153.4', CODEX_LATEST, [(0, 'ok')], reason='page_open')
    first = fake.commands[0]
    check(
        "Docker: straight to ~/.local (the image's npm folder belongs to root)",
        result.get('ok') and first[first.index('--prefix') + 1] == str(codex_update.user_prefix()),
        fake.commands,
    )
    deploy_info.deploy_mode = lambda: 'native'

    network_down = (
        1,
        'npm error code ENETUNREACH\nnpm error network down\n'
        'npm error A complete log of this run can be found in: /x.log',
    )
    fake, result = install_with('0.153.4', CODEX_LATEST, [network_down])
    check(
        "a failure never raises, says npm's reason, not the log path",
        not result.get('ok')
        and 'ENETUNREACH' in result.get('error', '')
        and 'complete log' not in result['error'],
        result,
    )
    check(
        'a failure hands the one command to type',
        result.get('manual') == 'npm install -g @openai/codex@latest',
    )

    fake, result = install_with('0.153.4', '0.153.4', [(0, 'added 1 package')])
    check(
        "installed but Naota still runs the old copy = said plainly, not 'done'",
        not result.get('ok') and '0.153.4' in result.get('error', ''),
        result,
    )

    file_locked = (
        1,
        'npm error code EBUSY\nnpm error resource busy or locked, rename '
        "'C:\\Users\\x\\AppData\\Roaming\\npm\\node_modules\\@openai\\codex'",
    )
    fake, result = install_with('0.153.4', CODEX_LATEST, [file_locked], reason='page_open')
    check(
        "Windows: Codex in use (a chat turn) = a plain sentence, not npm's EBUSY line",
        not result.get('ok') and 'EBUSY' not in result.get('error', '') and result.get('error'),
        result,
    )
    found = {'auto': True, 'can_update': True, 'newer': True, 'latest': CODEX_LATEST}
    after_wait = time.time() + cli_updates.RECENT_TRY_S + 1
    check(
        'in use is not a lasting failure: the page-open check may try that version again',
        not result.get('for_latest')
        and cli_updates.auto_due(found, codex_update.read_state(), after_wait),
    )

    def only_brew(name, *args, **kwargs):
        return '/opt/homebrew/bin/brew' if name == 'brew' else None

    claude_cli.find_codex_cli = lambda: '/opt/homebrew/Cellar/codex/0.150.0/bin/codex'
    codex_update.shutil.which = only_brew
    fake, result = install_with('0.150.0', CODEX_LATEST, [(0, 'upgraded')])
    check(
        'Homebrew Codex = brew upgrade codex',
        fake.commands[0][1:] == ['upgrade', 'codex'] and result.get('ok'),
        fake.commands,
    )
    check('Homebrew manual command', codex_update.manual_command() == 'brew upgrade codex')


def check_codex_update():
    saved = (
        codex_update._run,
        claude_cli._codex_version,
        claude_cli.find_codex_cli,
        deploy_info.deploy_mode,
        codex_update._npm_command,
        codex_update.shutil.which,
    )
    try:
        claude_cli.find_codex_cli = lambda: '/usr/local/bin/codex'
        codex_update._npm_command = lambda: ['npm']
        deploy_info.deploy_mode = lambda: 'native'
        check_codex_install_paths()
    finally:
        (
            codex_update._run,
            claude_cli._codex_version,
            claude_cli.find_codex_cli,
            deploy_info.deploy_mode,
            codex_update._npm_command,
            codex_update.shutil.which,
        ) = saved


def check_daily_pass():
    # A daily look that finds nothing newer waits a full day before the next one, not an hour.
    codex_update._state_path().unlink(missing_ok=True)
    check('never looked = due', codex_update.due())
    looked_at = 50000.0
    codex_update.mark_checked(now=looked_at)
    check(
        'looked, nothing newer = not due an hour later', not codex_update.due(now=looked_at + 3600)
    )
    check(
        'due again a day later',
        codex_update.due(now=looked_at + codex_update.PERIOD_S + 1),
    )
    main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
    check(
        'CANARY: the daily loop updates Codex too',
        '_update_codex("auto"' in main_source and 'codex_update.mark_checked()' in main_source,
    )


def check_npm_lookup():
    # npm is looked for in Node's usual folders as well as PATH (the Windows exe install).
    real_lookup = claude_cli.tim_binary
    claude_cli.tim_binary = lambda name: {'npm': '/opt/node/bin/npm'}.get(name)
    try:
        check(
            'npm found through claude_cli.tim_binary',
            os.name == 'nt' or codex_update._npm_command() == ['/opt/node/bin/npm'],
        )
    finally:
        claude_cli.tim_binary = real_lookup


def check_switch():
    check('switch missing = on', codex_update.setting_on({'model': {}}))
    switched_off = {'model': {codex_update.SETTING_KEY: False}}
    check('switch off is respected', not codex_update.setting_on(switched_off))
    os.environ['NAOTA_CODEX_AUTO_UPDATE'] = '0'
    check('NAOTA_CODEX_AUTO_UPDATE=0 wins over the switch', not codex_update.enabled({'model': {}}))
    del os.environ['NAOTA_CODEX_AUTO_UPDATE']


class ProcessResult:
    def __init__(self, returncode, stdout):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ''


def check_claude_keeps_target():
    saved = (claude_update._chay, claude_cli.find_claude_cli, deploy_info.deploy_mode)
    try:
        claude_cli.find_claude_cli = lambda: '/usr/local/bin/claude'
        deploy_info.deploy_mode = lambda: 'native'
        claude_update._chay = lambda cmd, timeout: ProcessResult(0, '2.1.337 (Claude Code)')
        result = claude_update.cap_nhat('page_open', '2.1.340')
        check(
            'claude update remembers for_latest',
            result.get('for_latest') == '2.1.340'
            and claude_update.doc_trang_thai().get('for_latest') == '2.1.340',
            result,
        )
    finally:
        claude_update._chay, claude_cli.find_claude_cli, deploy_info.deploy_mode = saved


I18N_KEYS = (
    'models.cli_upd_newer',
    'models.cli_upd_to',
    'models.cli_upd_auto_running',
    'models.cli_upd_auto_done',
    'models.cx_upd_btn',
    'models.cx_upd_ver',
    'models.cx_upd_manual',
    'models.cx_auto_label',
    'models.cx_auto_info',
    'models.cx_auto_env_off',
)


def check_page_wiring():
    main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
    check('GET /cli/updates exists', '@app.get("/cli/updates")' in main_source)
    check('POST /codex/update exists', '@app.post("/codex/update")' in main_source)
    saved_keys = '("fast", claude_update.SETTING_KEY, codex_update.SETTING_KEY)'
    check('the Codex switch is saved by POST /settings', saved_keys in main_source)
    dashboard = ROOT / 'dashboard'
    console = (dashboard / 'console.js').read_text(encoding='utf-8')
    updates_js = (dashboard / 'cli-updates.js').read_text(encoding='utf-8')
    index_html = (dashboard / 'index.html').read_text(encoding='utf-8')
    check('the ChatGPT card has the Codex update box', 'id="codexUpd"' in console)
    check(
        'CANARY: opening the Models page looks for new versions (auto=1)',
        'NaotaCliUpdates.load(el, true' in console
        and re.search(r"""['"]/cli/updates['"] \+ \(auto \? ['"]\?auto=1['"] : ['"]{2}\)""", updates_js),
    )
    check(
        'the update button posts /codex/update',
        re.search(r"""fetch(Json)?\(['"]/codex/update['"]""", updates_js),
    )
    check(
        'cli-updates.js loads with the lazy group models, not at start-up',
        '"/static/cli-updates.js?v=' in index_html
        and '<script src="/static/cli-updates.js' not in index_html
        and index_html.index('"models": [') < index_html.index('"/static/cli-updates.js'),
    )
    for lang in ('vi', 'en'):
        strings = json.loads((dashboard / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
        for key in I18N_KEYS:
            check(f'{lang}: {key}', bool(strings.get(key)))


check_npm_latest()
check_page_open_rule()
check_codex_update()
check_daily_pass()
check_npm_lookup()
check_switch()
check_claude_keeps_target()
check_page_wiring()

print()
if failures:
    print(f'{len(failures)} FAIL')
    raise SystemExit(1)
print('ALL OK')
