"""Run by launchd, the binary inside Tailscale.app has to be told to behave as the CLI.

    python tests/run.py tailscale_be_cli      (no network)

Seen on macOS with Naota installed as a LaunchAgent: Remote access reported "Tailscale not
signed in or stopped" while Tailscale.app was running. With no `tailscale` on PATH Naota falls
back to /Applications/Tailscale.app/Contents/MacOS/Tailscale, and that binary only acts as the
CLI from a terminal or when TAILSCALE_BE_CLI=1. Started by launchd it tried to open the GUI and
printed no JSON at all.

The stand-in binary below mimics that (JSON only when TAILSCALE_BE_CLI=1). What is checked:
  1. tailscale_info still reads the real state although the server's environment lacks the
     variable.
  2. The variable does not linger in the server's own environment afterwards.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-ts-be-cli-'))
os.environ.pop('TAILSCALE_BE_CLI', None)

import remote_tunnel as rt  # noqa: E402

failed_names = []
GUI_REFUSAL = (
    "The Tailscale GUI failed to start: The operation couldn't be completed. "
    '(Tailscale.CLIError error 3.)'
)


def check(name, passed, detail=''):
    if passed:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{detail}]' if detail else ''))
    failed_names.append(name)


def write_standin(folder):
    """Write a fake Tailscale binary: it refuses like the GUI unless the variable is set, and
    then prints status JSON for one node."""
    script = '\n'.join(
        [
            f'#!{sys.executable}',
            'import json, os, sys',
            'node = {"DNSName": "mac.tail1234.ts.net.", "TailscaleIPs": ["100.64.0.7"]}',
            'if os.environ.get("TAILSCALE_BE_CLI") != "1":',
            f'    print({GUI_REFUSAL!r})',
            '    sys.exit(1)',
            'print(json.dumps({"BackendState": "Running", "Self": node}))',
            '',
        ]
    )
    target = Path(folder) / 'Tailscale'
    target.write_text(script)
    target.chmod(0o755)
    return target


app_binary = write_standin(tempfile.mkdtemp(prefix='naota-ts-app-'))

if os.name != 'nt':
    status = rt.tailscale_info(str(app_binary))
    check(
        'the app binary answers as the CLI: backend Running',
        status.get('backend') == 'Running',
        status,
    )
    check(
        'DNS name and IP read',
        (status.get('dns_name'), status.get('ip')) == ('mac.tail1234.ts.net', '100.64.0.7'),
        status,
    )
    check("the server's own environment is untouched", 'TAILSCALE_BE_CLI' not in os.environ)
else:
    print('skip: the fake binary needs a POSIX shebang')

print()
if failed_names:
    print(f'{len(failed_names)} FAILED')
    raise SystemExit(1)
print('all ok')
