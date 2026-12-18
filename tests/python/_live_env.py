"""Keep tests away from the live Naota they may be started next to.

Incidents 2026-11-12 and 2026-11-22: on a VPS, Naota runs this repo's tests inside the live
container, whose environment holds NAOTA_STATE_DIR=/data/state (the real settings.json),
BRAINS_DIR=/brains and NAOTA_ADMIN_PASSWORD. tests/run.py handed that environment to every test,
and about two hundred tests only did `os.environ.setdefault('NAOTA_STATE_DIR', ...)`, which keeps
the live value. A test that creates the account then wrote it on the owner's machine, and both
times the owner's password was gone after a run, leaving the public sign-up form open to anyone.

`scrub(env)` removes that inheritance. It is applied by the runner (to the environment of each
test) and by every test process (`_paths` calls it on import), so `python tests/python/test_x.py`
and pytest are covered as well:
- a folder variable that does not point inside a temp folder is dropped, so the test falls back to
  its own folder;
- the deploy variables (admin account, bind address, deploy target) are always dropped. CI never
  sets them, so a test sees what it sees on CI.
A process that already went through it carries NAOTA_TEST_ENV_SCRUBBED, so a test that sets one of
these on purpose for a child process keeps it."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

SCRUBBED_FLAG = 'NAOTA_TEST_ENV_SCRUBBED'


# Folders that hold the owner's data. Kept only when a test pointed them into the temp folder.
DATA_DIR_VARS = (
    'NAOTA_STATE_DIR',
    'BRAINS_DIR',
    'BRAIN_PATH',
    'OBSIDIAN_VAULT_PATH',
    'NAOTA_SESSIONS_DB',
)


# Settings of the deployed machine. A test that needs one sets it itself.
DEPLOY_SETTINGS = (
    'NAOTA_ADMIN_PASSWORD',
    'NAOTA_ADMIN_USER',
    'NAOTA_RESET_2FA',
    'NAOTA_REQUIRE_LOGIN',
    'NAOTA_SETUP_2FA',
    'NAOTA_HOST',
    'NAOTA_BIND',
    'NAOTA_PORT',
    'NAOTA_HOST_PORT',
    'NAOTA_DEPLOY_TARGET',
    'NAOTA_AUTO_UPDATE',
    'DOMAIN_NAME',
    'NAOTA_NAME',
    'WATCHTOWER_TOKEN',
)


def _temp_roots(env) -> list:
    temp_roots = [tempfile.gettempdir()]
    for var in ('NAOTA_TEST_TMP', 'TMP', 'TEMP', 'TMPDIR'):
        if env.get(var):
            temp_roots.append(env[var])
    resolved = []
    for root in temp_roots:
        try:
            resolved.append(Path(root).resolve())
        except (OSError, RuntimeError):
            continue
    return resolved


def _inside(path: str, temp_roots) -> bool:
    try:
        resolved_path = Path(path).resolve()
    except (OSError, RuntimeError):
        return False
    return any(resolved_path == root or root in resolved_path.parents for root in temp_roots)


def scrub(env=None, *, mark: bool = True):
    env = os.environ if env is None else env
    if env.get(SCRUBBED_FLAG):
        return env
    temp_roots = _temp_roots(env)
    for var in DATA_DIR_VARS:
        value = env.get(var)
        if value is not None and not _inside(value, temp_roots):
            env.pop(var, None)
    for var in DEPLOY_SETTINGS:
        env.pop(var, None)
    if mark:
        env[SCRUBBED_FLAG] = '1'
    return env
