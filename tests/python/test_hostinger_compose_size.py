"""Keep docker-compose.hostinger.yml within what hPanel's compose editor will deploy.

Run with: python tests/run.py hostinger_compose_size

History, all from owner reports:
- 2026-11-14: Deploy was refused, even after changing one line. The file had reached 33,167
  characters while hPanel stops at 32,768, because the `guard` service (0.557.1) embedded the whole
  of docker/guard.py, docstrings and comments included. A trimmed copy (tools/sync_guard.py) fixed
  it.
- 2026-11-21: the Hostinger link broke again although docker-compose.yml deployed. At 28,386
  characters the file looked fine, yet JSON with non-ASCII escaped turned it into 35,485, since
  each Vietnamese letter becomes six characters. Comments went English and pure ASCII.
- Later: an installer adding a domain saw the same error on a 23,847-character file. Base64,
  another usual way to ship a file in a request, adds a third (31,796), so a small edit was
  enough to cross the line. Comments were trimmed again.

Hostinger never says how it counts, so the file must pass every likely measure: characters,
UTF-8 bytes, both JSON flavours and base64 (also with the CRLF line ends a browser text box may
send), each with spare room for the installer's own edits (a domain in the Traefik labels, a
port, a name).

If this fails, shorten the comments in docker-compose.hostinger.yml (long explanations live in
docs/dev/hostinger-compose.md or docker/guard.py). Never remove settings to make room.
"""

from _paths import ROOT  # noqa: E402,F401
import base64
import json
import sys

failed_checks = []


def check(label, passed):
    print(f'{"PASS" if passed else "FAIL"}: {label}')
    if not passed:
        failed_checks.append(label)


HPANEL_LIMIT = 32768  # hPanel blocks Deploy once the editor holds more characters than this
EDIT_ROOM = 2048  # headroom for whatever the installer types in that editor
BUDGET = HPANEL_LIMIT - EDIT_ROOM
ROOM_NOTE = f"leaves {EDIT_ROOM} for the installer's edits"

compose = (ROOT / 'docker-compose.hostinger.yml').read_text(encoding='utf-8')
char_count = len(compose)
byte_count = len(compose.encode('utf-8'))
print(
    f'docker-compose.hostinger.yml: {char_count} characters, {byte_count} bytes (budget {BUDGET})'
)
check(f"within hPanel's {HPANEL_LIMIT} characters", char_count <= HPANEL_LIMIT)
check(f'within {HPANEL_LIMIT} bytes as well', byte_count <= HPANEL_LIMIT)
check(f'{ROOM_NOTE}, counted in characters', char_count <= BUDGET)
check(f'{ROOM_NOTE}, counted in bytes', byte_count <= BUDGET)


def json_length(text, escape_non_ascii):
    """Length of the JSON string body (outer quotes dropped).

    A JavaScript encoder keeps non-ASCII as is. PHP's default turns non-ASCII into \\uXXXX and
    also writes every "/" as "\\/", so that case adds one character per slash.
    """
    body = len(json.dumps(text, ensure_ascii=escape_non_ascii)) - 2
    return body + text.count('/') if escape_non_ascii else body


js_length = json_length(compose, escape_non_ascii=False)
php_length = json_length(compose, escape_non_ascii=True)
print(f'JSON-encoded: {js_length} (non-ASCII kept), {php_length} (non-ASCII and slashes escaped)')
check(f'{ROOM_NOTE}, JSON-encoded', js_length <= BUDGET)
check(f'{ROOM_NOTE}, JSON-encoded with non-ASCII and slashes escaped', php_length <= BUDGET)


def base64_length(text):
    """Base64 spends four characters on every three bytes."""
    return len(base64.b64encode(text.encode('utf-8')))


plain_b64 = base64_length(compose)
crlf_b64 = base64_length(compose.replace('\n', '\r\n'))
print(f'base64: {plain_b64}, with CRLF line ends: {crlf_b64}')
check(f'{ROOM_NOTE}, base64-encoded', plain_b64 <= BUDGET)
check(f'{ROOM_NOTE}, base64-encoded with CRLF line ends', crlf_b64 <= BUDGET)

wide_chars = sorted({ch for ch in compose if ord(ch) > 127})
check('pure ASCII (each escaped non-ASCII character costs six)', not wide_chars)
if wide_chars:
    print('non-ASCII characters:', ''.join(wide_chars[:40]))

if failed_checks:
    print('\nFAILED:', ', '.join(failed_checks))
    print("Shorten comments in docker-compose.hostinger.yml; see this file's docstring.")
    sys.exit(1)
print('\nOK - test_hostinger_compose_size: all passed')
