#!/usr/bin/env python3
"""Confirm the four subscription brains are installed, judged exactly as Naota judges them.

Run it with the install's own interpreter:
    <install dir>/.venv/bin/python packaging/check_brains.py
    (on Windows the interpreter is .venv\\Scripts\\python.exe)

The check calls the server's own finders, which look on PATH and in the vendor install folders
the server also searches. A CLI the installer placed off PATH therefore passes when Naota would
find it, and one Naota would miss fails here. The desktop-installers workflow runs this right
after a fresh install; the exit code is 1 when something is missing, with the names listed."""

import sys
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent / 'server'
sys.path.insert(0, str(SERVER_DIR))

import antigravity_cli  # noqa: E402
import claude_cli  # noqa: E402
import grok_cli  # noqa: E402

BRAINS = [
    ('Claude Code', claude_cli.find_claude_cli),
    ('Codex (ChatGPT)', claude_cli.find_codex_cli),
    ('Antigravity CLI', antigravity_cli.find_antigravity_cli),
    ('Grok Build', grok_cli.find_grok_cli),
]


def _report_line(label: str, location) -> str:
    status = 'ok     ' if location else 'MISSING'
    return f'{status} {label}: {location or "-"}'


def main() -> int:
    absent = []
    for label, locate in BRAINS:
        location = locate()
        print(_report_line(label, location))
        if not location:
            absent.append(label)
    if absent:
        print('Missing: ' + ', '.join(absent))
    else:
        print('All four brains installed.')
    return 1 if absent else 0


if __name__ == '__main__':
    raise SystemExit(main())
