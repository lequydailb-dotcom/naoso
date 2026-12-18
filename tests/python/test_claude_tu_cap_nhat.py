"""Claude Code has to update itself so that new models show up in Naota on their own.

    python tests/run.py claude_tu_cap_nhat

The real bug: Naota did not offer a new model (e.g. Sonnet 5.5) even though it was believed to
update automatically. Reading the model list from the `claude` binary worked fine; the binary
itself was stuck. Claude Code only updates itself when someone opens it and types, but Naota runs
it in the background, so the machine sat on 2.1.232 for six weeks. The Docker image was stuck in a
different way: the gha cache kept the `npm install -g @anthropic-ai/claude-code@latest` layer
because the command text never changed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import subprocess
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-claude-upd-')

import claude_cli  # noqa: E402
import claude_update as cu  # noqa: E402
import config as cfgmod  # noqa: E402
import deploy_info  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed, actual=''):
    detail = f'  [{actual}]' if actual and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


class Completed:
    """The bits of subprocess.CompletedProcess that claude_update reads."""

    def __init__(self, returncode, stdout):
        self.returncode, self.stdout, self.stderr = returncode, stdout, ''


def fake_claude(version_before, version_after, update_rc=0, update_output='Successfully updated'):
    """Pretend to be `claude --version` / `claude update`: once update succeeds, --version reports
    the newer build. Returns (runner, record of the commands seen)."""
    record = {'updated': False, 'commands': []}

    def run(cmd, timeout):
        record['commands'].append(cmd[1:])
        if cmd[1:] == ['update']:
            record['updated'] = update_rc == 0
            return Completed(update_rc, update_output)
        current = version_after if record['updated'] else version_before
        return Completed(0, f'{current} (Claude Code)\n')

    return run, record


def set_switch(on):
    cfgmod.update_settings({'model': {cu.SETTING_KEY: on}})


saved = (cu._chay, claude_cli.find_claude_cli, deploy_info.deploy_mode)
try:
    claude_cli.find_claude_cli = lambda: 'C:/gia/claude.exe'
    deploy_info.deploy_mode = lambda: 'windows'

    # 1. The update runs and the version changes: report it and remember it.
    cu._chay, record = fake_claude('2.1.232', '2.1.284')
    outcome = cu.cap_nhat('tu_dong')
    check(
        'a successful update is ok and reports the version change',
        outcome.get('ok')
        and outcome.get('doi')
        and (outcome['truoc'], outcome['sau']) == ('2.1.232', '2.1.284'),
        outcome,
    )
    check('it runs exactly `claude update`', ['update'] in record['commands'], record['commands'])
    check('the result is stored for the Models card', cu.doc_trang_thai().get('sau') == '2.1.284')
    check('right after a try it is not due again', not cu.den_han())
    check('after 24 hours it is due', cu.den_han(time.time() + cu.CHU_KY + 1))

    # 2. Already current.
    cu._chay, _ = fake_claude('2.1.284', '2.1.284')
    outcome = cu.cap_nhat()
    check(
        'already current: ok but no change reported',
        outcome.get('ok') and not outcome.get('doi'),
        outcome,
    )

    # 3. Failure: pass on what the CLI said, never raise.
    cu._chay, _ = fake_claude(
        '2.1.284',
        '2.1.284',
        update_rc=1,
        update_output='Checking...\nClaude is managed by Homebrew. Run brew upgrade.',
    )
    outcome = cu.cap_nhat()
    check(
        "a failure returns ok=False with the CLI's last line",
        not outcome.get('ok') and 'Homebrew' in (outcome.get('error') or ''),
        outcome,
    )

    # 4. Docker: the CLI is left alone.
    deploy_info.deploy_mode = lambda: 'docker'
    cu._chay, record = fake_claude('1', '2')
    outcome = cu.cap_nhat()
    check(
        "Docker does not run `claude update` (root's CLI, the naota user cannot write it)",
        outcome.get('docker') and not record['commands'],
        outcome,
    )
    deploy_info.deploy_mode = lambda: 'windows'

    # 5. Not installed.
    claude_cli.find_claude_cli = lambda: None
    check(
        'no Claude Code installed is reported plainly',
        'Chưa thấy' in (cu.cap_nhat().get('error') or ''),
    )
finally:
    cu._chay, claude_cli.find_claude_cli, deploy_info.deploy_mode = saved

# 6. The Claude Desktop app sets DISABLE_AUTOUPDATER=1; it must be stripped or `claude update`
#    refuses to run.
os.environ['DISABLE_AUTOUPDATER'] = '1'
child = cu._chay(
    [sys.executable, '-c', "import os;print(os.environ.get('DISABLE_AUTOUPDATER'))"], 30
)
check(
    "DISABLE_AUTOUPDATER is removed from the child's environment",
    child.stdout.strip() == 'None',
    child.stdout,
)
os.environ.pop('DISABLE_AUTOUPDATER', None)

# 7. An environment variable can switch it off.
os.environ['NAOTA_CLAUDE_AUTO_UPDATE'] = '0'
check('NAOTA_CLAUDE_AUTO_UPDATE=0 stops the daily pass', not cu.bat())
os.environ.pop('NAOTA_CLAUDE_AUTO_UPDATE')
check('on by default', cu.bat())

# 7b. The on/off switch on the Models page. The environment variable remains an override that can
#     only force the updater OFF.
import json  # noqa: E402

check('the switch defaults to on in config', cfgmod._DEFAULT['model'].get(cu.SETTING_KEY) is True)
set_switch(False)
check('the saved switch turns the daily update off', not cu.bat())
os.environ['NAOTA_CLAUDE_AUTO_UPDATE'] = '1'
check('env set to 1 does not override a switch the user turned off', not cu.bat())
set_switch(True)
check('switch on and env 1 means on', cu.bat())
os.environ['NAOTA_CLAUDE_AUTO_UPDATE'] = 'off'
check('env off still forces it off over a switch that is on', not cu.bat() and cu.env_off())
os.environ.pop('NAOTA_CLAUDE_AUTO_UPDATE')
check('no env var: env_off is False', not cu.env_off())


# POST /settings keeps an allowlist per key: a new key needs its own branch or it is dropped.
def post_model_setting(value):
    payload = json.dumps({cu.SETTING_KEY: value})
    return asyncio.run(main.settings_set(section='model', data=payload))


for value in (False, True):
    reply = post_model_setting(value)
    check(
        f'POST /settings section=model saves claude_auto_update={str(value).lower()}',
        cfgmod.read_settings()['model'].get(cu.SETTING_KEY) is value and bool(cu.bat()) == value,
        reply,
    )

# /claude/status carries the switch state for the card without running the CLI.
saved_auth_status = main.claude_auth_status
try:
    main.claude_auth_status = lambda bo_qua_cache=False: {'connected': True}
    set_switch(False)
    status = main.claude_status()
    check(
        '/claude/status reports auto_update=false and no env lock',
        status.get('auto_update') is False and status.get('auto_update_env_off') is False,
        status,
    )
    os.environ['NAOTA_CLAUDE_AUTO_UPDATE'] = '0'
    status = main.claude_status()
    check('/claude/status reports the env lock', status.get('auto_update_env_off') is True, status)
    os.environ.pop('NAOTA_CLAUDE_AUTO_UPDATE')
finally:
    main.claude_auth_status = saved_auth_status


# The background loop has to consult the switch on EVERY pass: being off at startup must not end
# the loop for good, and switching it off later must stop the next run, all without a restart.
class StopLoop(BaseException):
    pass


def run_update_loop(passes, before_pass):
    """Drive the startup loop through `passes` hourly passes; before_pass(hour) runs ahead of each
    pass after the first. Returns (updates run as (hour, reason), tasks created)."""
    updates, tasks = [], []
    real_sleep, real_create_task = asyncio.sleep, asyncio.create_task
    saved_hooks = (
        main._cap_nhat_claude,
        cu.den_han,
        claude_cli.find_claude_cli,
        deploy_info.deploy_mode,
    )
    clock = {'hour': 0}

    async def hourly_sleep(seconds):
        if seconds == 3600:
            clock['hour'] += 1
            if clock['hour'] >= passes:
                raise StopLoop()
            before_pass(clock['hour'])
        await real_sleep(0)

    async def record_update(reason):
        updates.append((clock['hour'], reason))
        return {'ok': True}

    def capture_task(coro):
        tasks.append(real_create_task(coro))
        return tasks[-1]

    async def start_and_wait():
        await main._tu_cap_nhat_claude()
        if tasks:
            try:
                await tasks[0]
            except StopLoop:
                pass

    try:
        asyncio.sleep = hourly_sleep
        asyncio.create_task = capture_task
        main._cap_nhat_claude = record_update
        cu.den_han = lambda now=None: True
        claude_cli.find_claude_cli = lambda: 'C:/fake/claude.exe'
        deploy_info.deploy_mode = lambda: 'windows'
        asyncio.run(start_and_wait())
    finally:
        asyncio.sleep, asyncio.create_task = real_sleep, real_create_task
        (
            main._cap_nhat_claude,
            cu.den_han,
            claude_cli.find_claude_cli,
            deploy_info.deploy_mode,
        ) = saved_hooks
    return updates, tasks


set_switch(False)
updates, tasks = run_update_loop(3, lambda hour: set_switch(hour >= 1))
check('the loop still starts when the switch is off at startup', len(tasks) == 1)
check(
    'switch off: no update; switched on later: the next pass updates without a restart',
    [hour for hour, _ in updates] == [1, 2],
    updates,
)
set_switch(True)
updates, _ = run_update_loop(3, lambda hour: set_switch(False))
check(
    'switch on: updates; switched off later: the next pass does not',
    [hour for hour, _ in updates] == [0],
    updates,
)
set_switch(True)

# 8. Server side: after moving to a new build, report the NEW models.
saved = (cu.cap_nhat, claude_cli.list_models, main.provider_models_index)
try:
    model_list = {'ids': ['sonnet', 'claude-sonnet-5']}
    claude_cli.list_models = lambda: list(model_list['ids'])

    def update_brings_new_model(ly_do, target=''):
        model_list['ids'] = ['sonnet', 'claude-sonnet-5-5', 'claude-sonnet-5']
        return {'ok': True, 'doi': True, 'truoc': '2.1.232', 'sau': '2.1.284'}

    async def live_models_index(provider, refresh=False):
        return {'models': claude_cli.list_models(), 'live': True}

    cu.cap_nhat = update_brings_new_model
    main.provider_models_index = live_models_index
    main._PROV_MODELS_CACHE['anthropic-cli'] = {'ids': ['cu'], 'ts': time.time()}
    outcome = asyncio.run(main._cap_nhat_claude('tay'))
    check(
        'CANARY: Sonnet 5.5 is reported as the new model',
        outcome.get('model_moi') == ['claude-sonnet-5-5'],
        outcome,
    )
    check('the cached old model list is dropped', 'anthropic-cli' not in main._PROV_MODELS_CACHE)
finally:
    cu.cap_nhat, claude_cli.list_models, main.provider_models_index = saved

check(
    'POST /claude/update exists',
    any(
        getattr(route, 'path', '') == '/claude/update'
        and 'POST' in getattr(route, 'methods', set())
        for route in main.app.routes
    ),
)

# 9. The last-resort model lists and the Docker image.
providers = {entry['id']: entry for entry in main.PROVIDER_DEFS}
for provider_id in ('anthropic-cli', 'anthropic-api'):
    check(
        f'fallback list of {provider_id} has Sonnet 5.5 and Opus 5.5',
        {'claude-sonnet-5-5', 'claude-opus-5-5'} <= set(providers[provider_id]['default_models']),
    )
check(
    'the default config catalog has Sonnet 5.5',
    'claude-sonnet-5-5' in cfgmod._DEFAULT['model']['catalog']['claude'],
)
workflow_path = os.path.join(ROOT, '.github', 'workflows', 'docker-publish.yml')
docker_workflow = open(workflow_path, encoding='utf-8').read()
check(
    'CI passes the real Claude Code version into the build (busting the npm layer cache)',
    'CLAUDE_CLI_VERSION=${{ env.CLAUDE_CLI_VERSION }}' in docker_workflow
    and 'npm view @anthropic-ai/claude-code@latest version' in docker_workflow,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
