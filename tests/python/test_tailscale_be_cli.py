"""Under launchd, the binary inside Tailscale.app must be told to act as the CLI.

    python tests/run.py tailscale_be_cli      (no network)

Seen on macOS with Naota as a LaunchAgent: Remote access said "Tailscale not signed in or stopped"
although Tailscale.app was up. With no `tailscale` on PATH, Naota uses
/Applications/Tailscale.app/Contents/MacOS/Tailscale instead, and that binary only behaves as the
CLI from a terminal or when TAILSCALE_BE_CLI=1. Launched by launchd it tried to open the GUI and
printed no JSON at all.

A stand-in binary below copies that behaviour (JSON only when TAILSCALE_BE_CLI=1). Checked:
  1. tailscale_info still gets the real state though the server's environment lacks the variable.
  2. The variable is not left behind in the server's own environment.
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


def check(name, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + name + note)
    if not passed:
        failed_names.append(name)


# The stand-in: refuses like the GUI unless the variable is set, then prints status JSON.
APP_STANDIN = f"""#!{sys.executable}
import json
import os
import sys

SELF_NODE = {{"DNSName": "mac.tail1234.ts.net.", "TailscaleIPs": ["100.64.0.7"]}}
if os.environ.get("TAILSCALE_BE_CLI") == "1":
    print(json.dumps({{"BackendState": "Running", "Self": SELF_NODE}}))
else:
    print("The Tailscale GUI failed to start: The operation couldn't be completed. (Tailscale.CLIError error 3.)")
    sys.exit(1)
"""

app_binary = Path(tempfile.mkdtemp(prefix='naota-ts-app-')) / 'Tailscale'
app_binary.write_text(APP_STANDIN)
app_binary.chmod(0o755)

if os.name == 'nt':
    print('skip: the fake binary needs a POSIX shebang')
else:
    status = rt.tailscale_info(str(app_binary))
    check(
        'the app binary answers as the CLI: backend Running',
        status.get('backend') == 'Running',
        status,
    )
    check(
        'DNS name and IP read',
        status.get('dns_name') == 'mac.tail1234.ts.net' and status.get('ip') == '100.64.0.7',
        status,
    )
    check("the server's own environment is untouched", 'TAILSCALE_BE_CLI' not in os.environ)

print()
if failed_names:
    print(f'{len(failed_names)} FAILED')
    raise SystemExit(1)
print('all ok')
