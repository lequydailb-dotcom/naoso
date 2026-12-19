"""Read how the Docker container's own boot-time CLI installs are going.

When Antigravity CLI (`agy`) or Grok Build (`grok`) is missing, `docker/entrypoint.sh`
installs it in the background and keeps one line per CLI in
`<NAOTA_HOME_PERSIST>/.cli-auto-install/<bin>`: `installing <epoch>`, `ok <epoch>` or
`failed <epoch>`. This module only READS those files, so the Models page can say that Naota
is installing the CLI instead of giving a Hostinger user a command with no terminal to run it.

Outside Docker the folder is absent and every answer is "" (nothing to report), leaving the
native install path (install.sh / install.ps1) untouched."""

import os
import time
from pathlib import Path

# A run that never recorded its outcome (say the container died mid-download) must not show
# "installing" forever; past this age the card offers the manual command again.
STUCK_AFTER_S = 900  # fifteen minutes
_FINAL_WORDS = frozenset({'ok', 'failed'})


def state_dir() -> Path:
    home = os.getenv('NAOTA_HOME_PERSIST') or '/data/home'
    return Path(home, '.cli-auto-install')


def _read_words(cli_name: str) -> list[str]:
    try:
        return (state_dir() / cli_name).read_text(encoding='utf-8').split()
    except (OSError, ValueError):
        return []


def _stamp(words: list[str]) -> float:
    if len(words) < 2:
        return 0.0
    try:
        return float(words[1])
    except ValueError:
        return 0.0


def state(cli_name: str) -> str:
    """One of "installing", "failed", "ok", or "" when the container never tried (no Docker, or off)."""
    words = _read_words(cli_name)
    status = words[0] if words else ''
    if status != 'installing':
        return status if status in _FINAL_WORDS else ''
    started = _stamp(words)
    overdue = bool(started) and time.time() - started > STUCK_AFTER_S
    return 'failed' if overdue else 'installing'


def log_path() -> str:
    """The installers' output file, for the owner or support to read after a failure."""
    return str(state_dir().joinpath('install.log'))
