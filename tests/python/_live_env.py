"""Stop a test run from touching the real Naota installed on the same machine.

Why this exists (2026-11-12 and again 2026-11-22): on a VPS the test suite ran inside the live
container. That environment carries NAOTA_STATE_DIR=/data/state (where the real settings.json
lives), BRAINS_DIR=/brains and NAOTA_ADMIN_PASSWORD. tests/run.py passed it straight to each test,
and roughly two hundred tests used `os.environ.setdefault('NAOTA_STATE_DIR', ...)`, which leaves an
existing value alone. The test that creates the admin account therefore wrote into the owner's
state, and twice the owner's password vanished, leaving the sign-up page open to strangers.

`scrub(env)` cuts that inheritance. The runner applies it to every child environment, and each
test process applies it again when `_paths` is imported, so a bare `python tests/python/test_x.py`
or a pytest run is protected too. The rules:
- a data-folder variable survives only if it points somewhere under a temp folder; otherwise it is
  removed and the test uses its own folder;
- deploy variables (admin login, bind address, deploy target and so on) are always removed. CI
  never sets them, so a local run sees the same thing CI sees.
After one pass the environment carries NAOTA_TEST_ENV_SCRUBBED, so later passes leave it alone and
a test can still hand one of these variables to a child process on purpose.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

SCRUBBED_FLAG = 'NAOTA_TEST_ENV_SCRUBBED'

# Where the owner's data lives. Only a value under a temp folder is trusted to be a test's own.
DATA_DIR_VARS = (
    'NAOTA_STATE_DIR',
    'BRAINS_DIR',
    'BRAIN_PATH',
    'OBSIDIAN_VAULT_PATH',
    'NAOTA_SESSIONS_DB',
)

# Configuration of a deployed server. Tests that need one of these set it explicitly.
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

TEMP_VARS = ('NAOTA_TEST_TMP', 'TMP', 'TEMP', 'TMPDIR')


def _real_path(raw):
    """Fully resolved Path, or None when the path cannot be resolved at all."""
    try:
        return Path(raw).resolve()
    except (OSError, RuntimeError):
        return None


def _temp_folders(env) -> list:
    candidates = [tempfile.gettempdir()] + [env[name] for name in TEMP_VARS if env.get(name)]
    resolved = (_real_path(raw) for raw in candidates)
    return [root for root in resolved if root is not None]


def _inside(path: str, temp_roots) -> bool:
    target = _real_path(path)
    return target is not None and any(
        target == root or root in target.parents for root in temp_roots
    )


def scrub(env=None, *, mark: bool = True):
    """Drop inherited live-server variables from `env` (os.environ by default) and return it."""
    if env is None:
        env = os.environ
    if env.get(SCRUBBED_FLAG):
        return env
    trusted_roots = _temp_folders(env)
    untrusted = [
        name
        for name in DATA_DIR_VARS
        if env.get(name) is not None and not _inside(env[name], trusted_roots)
    ]
    for name in untrusted + list(DEPLOY_SETTINGS):
        env.pop(name, None)
    if mark:
        env[SCRUBBED_FLAG] = '1'
    return env
