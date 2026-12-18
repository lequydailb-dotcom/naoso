"""A Playwright connection must use the browser Naota downloaded, whatever its
revision number.

    python tests/run.py playwright_executable_path

Reported from a team chat on 16/11/2026: every Playwright tool call failed with

    Browser "chrome-for-testing" is not installed; expected executable at
    /data/state/browsers/chromium-1254/chrome-linux64/chrome

The connector starts `npx -y @playwright/mcp@latest` (0.0.85 at the time, on
playwright-core 1.66.0-alpha, which expects the FULL build `chromium-1254`).
Naota's own download button runs `npx -y playwright@latest install --only-shell
chromium` (1.65.1 at the time), which fetches the headless shell
`chromium_headless_shell-1255` and cleans out every build that no registered
Playwright still refers to, `chromium-1254` among them. Two packages on separate
release schedules want two different revisions, and the MCP never falls back to a
headless shell on its own.

The fix: when the MCP drives Chromium and Naota has a downloaded build, Naota
names the exact file to run (PLAYWRIGHT_MCP_EXECUTABLE_PATH). Checked by hand on
the affected machine: with that variable, the same MCP 0.0.85 navigates and takes
screenshots on `chromium_headless_shell-1255`.

Covered here:
  1. With only Naota's headless shell on disk, a Playwright connection is given that file.
  2. When a full build sits next to the headless shell, the full build is used.
  3. A browser the user picked is never overridden: another browser, their own executable path,
     a CDP endpoint, a browser flag in the args, a config file.
  4. The headless shell is not handed over when the user wants to SEE the window (it has none).
  5. Nothing downloaded, no variable; a connection that is not Playwright gets nothing."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import shutil
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pwexe-')

import mcp_store  # noqa: E402
import optional_tools as ot  # noqa: E402

EXE_VAR = 'PLAYWRIGHT_MCP_EXECUTABLE_PATH'
HEADLESS_SHELL = 'chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell'
FULL_BUILD = 'chromium-1254/chrome-linux64/chrome'
PLAYWRIGHT_ARGS = ['-y', '@playwright/mcp@latest']

failed_labels = []


def expect(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + (f'  [{note}]' if not passed and note else ''))
    if not passed:
        failed_labels.append(label)


def lay_out_builds(*relative_paths):
    """Replace BROWSERS_DIR with empty stand-ins for the given browser builds and
    return their absolute paths."""
    shutil.rmtree(ot.BROWSERS_DIR, ignore_errors=True)
    for relative in relative_paths:
        target = ot.BROWSERS_DIR / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text('')
    return [str(ot.BROWSERS_DIR / relative) for relative in relative_paths]


def connection_env(args=None, env=None, command='npx'):
    """Add a stdio connection, read the env mcp_store resolves for it, then delete it."""
    connection_id, error = mcp_store.add_connection(
        'custom',
        {
            'label': 'pw-test',
            'transport': 'stdio',
            'command': command,
            'args': PLAYWRIGHT_ARGS if args is None else args,
            'env': env or {},
        },
    )
    assert connection_id, error
    try:
        rows = mcp_store.resolved(enabled_only=False)
        return next(row for row in rows if row['id'] == connection_id)['env']
    finally:
        mcp_store.delete_connection(connection_id)


def expect_exe(label, env, wanted):
    expect(label, env.get(EXE_VAR) == wanted, str(env.get(EXE_VAR)))


def expect_no_exe(label, env):
    expect(label, EXE_VAR not in env, str(env.get(EXE_VAR)))


# ---- 1. Only Naota's headless shell is on disk ----
(shell_path,) = lay_out_builds(HEADLESS_SHELL)
env = connection_env()
expect_exe('headless shell only: the connection gets the executable path', env, shell_path)
expect(
    'headless shell only: the browsers folder is still passed',
    env.get(ot.ENV_BROWSERS_PATH) == str(ot.BROWSERS_DIR),
)
expect_exe(
    'user typed chromium (the advice given on 16/11): still gets the path',
    connection_env(env={'PLAYWRIGHT_MCP_BROWSER': 'chromium', 'PLAYWRIGHT_MCP_HEADLESS': 'true'}),
    shell_path,
)

# ---- 2. A full build is preferred ----
full_path, shell_path = lay_out_builds(FULL_BUILD, HEADLESS_SHELL)
expect_exe('full build and headless shell: the full build is used', connection_env(), full_path)
expect_exe(
    'full build can show a window: still passed when headless is off',
    connection_env(env={'PLAYWRIGHT_MCP_HEADLESS': 'false'}),
    full_path,
)

# ---- 3. The user's own browser choice always wins ----
lay_out_builds(HEADLESS_SHELL)
USER_CHOICES = [
    ('browser firefox', {'env': {'PLAYWRIGHT_MCP_BROWSER': 'firefox'}}),
    ('browser chrome', {'env': {'PLAYWRIGHT_MCP_BROWSER': 'chrome'}}),
    ('CDP endpoint', {'env': {'PLAYWRIGHT_MCP_CDP_ENDPOINT': 'http://127.0.0.1:9222'}}),
    ('remote endpoint', {'env': {'PLAYWRIGHT_MCP_ENDPOINT': 'ws://127.0.0.1:3000'}}),
    ('browser extension', {'env': {'PLAYWRIGHT_MCP_EXTENSION': 'true'}}),
    ('config file', {'env': {'PLAYWRIGHT_MCP_CONFIG': '/tmp/pw.json'}}),
    ('--browser in args', {'args': PLAYWRIGHT_ARGS + ['--browser', 'chromium']}),
    ('--browser= in args', {'args': PLAYWRIGHT_ARGS + ['--browser=msedge']}),
    ('--executable-path in args', {'args': PLAYWRIGHT_ARGS + ['--executable-path', '/opt/c']}),
    ('--cdp-endpoint in args', {'args': PLAYWRIGHT_ARGS + ['--cdp-endpoint=http://x:9222']}),
    ('--extension in args', {'args': PLAYWRIGHT_ARGS + ['--extension']}),
    ('--config in args', {'args': PLAYWRIGHT_ARGS + ['--config', '/tmp/pw.json']}),
]
for choice, connection_kwargs in USER_CHOICES:
    expect_no_exe(
        f'user chose their own browser ({choice}): no executable path added',
        connection_env(**connection_kwargs),
    )
expect_exe(
    "user's own executable path is kept",
    connection_env(env={EXE_VAR: '/opt/my/chrome'}),
    '/opt/my/chrome',
)

# ---- 4. A headless shell cannot open a visible window ----
for headless_off in ('false', '0', 'no', 'FALSE'):
    expect_no_exe(
        f'headless={headless_off} with only a headless shell: not handed over',
        connection_env(env={'PLAYWRIGHT_MCP_HEADLESS': headless_off}),
    )

# ---- 5. Nothing to point at, or not Playwright at all ----
lay_out_builds()
expect_no_exe('no download: no executable path', connection_env())
lay_out_builds(HEADLESS_SHELL)
expect_no_exe(
    'a connection that is not Playwright gets nothing',
    connection_env(args=['-y', 'some-other-mcp'], command='npx'),
)

# ---- The helpers by themselves, for callers other than mcp_store ----
(full_path,) = lay_out_builds(FULL_BUILD)
expect(
    'executable_env answers on a plain env',
    ot.executable_env({}) == {EXE_VAR: full_path},
    str(ot.executable_env({})),
)
expect(
    'executable_env reads a browser flag from args',
    ot.executable_env({}, ['--browser', 'webkit']) == {},
)
expect('downloaded_executable finds the build', ot.downloaded_executable() == full_path)
shutil.rmtree(ot.BROWSERS_DIR, ignore_errors=True)
expect('downloaded_executable is empty with no download', ot.downloaded_executable() == '')

print()
print(f'{len(failed_labels)} failed' if failed_labels else 'all ok')
raise SystemExit(1 if failed_labels else 0)
