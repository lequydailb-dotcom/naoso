"""docker-compose.hostinger.yml must stay small enough for hPanel's compose editor.

Run: python tests/run.py hostinger_compose_size

Owner report 2026-11-14: hPanel's compose editor would not Deploy, even after a one-line edit,
because the file had reached 33,167 characters and the limit is 32,768. The `guard` service
(0.557.1) had brought a full inline copy of docker/guard.py, docstrings and comments included.

The fix inlines a compact copy instead (tools/sync_guard.py). This test holds the file under the
limit and keeps space free for what the installer edits in that editor (a domain in the Traefik
labels, a port, a name). Hostinger does not say how it measures, so every plausible count has to
fit: characters, UTF-8 bytes, and the text as encoded for transport.

Owner report 2026-11-21: the Hostinger link failed again while docker-compose.yml deployed fine.
The file was 28,386 characters, under the limit, but 35,485 after JSON encoding, since an encoder
that escapes non-ASCII spends six characters on every Vietnamese letter. Comments are now English
and ASCII only, and the encoded forms are counted here too.

Later an installer adding a domain saw the same message with a 23,847-character file. Base64,
another usual way to send a file in a request, adds a third (31,796), so a short edit went over.
The comments were cut again, and base64 is counted as well, also with the CRLF line ends a browser
text box may send.

Over budget? Shorten the comments in docker-compose.hostinger.yml (long explanations go to
docs/dev/hostinger-compose.md or docker/guard.py), never the settings.
"""

from _paths import ROOT  # noqa: E402,F401
import base64
import json
import sys

FAIL = []


def expect(label, ok):
    print(('PASS' if ok else 'FAIL') + ': ' + label)
    if not ok:
        FAIL.append(label)


HPANEL_LIMIT = 32768  # characters hPanel's compose editor takes before it blocks Deploy
EDIT_ROOM = 2048  # left free for whatever the installer types into that editor
BUDGET = HPANEL_LIMIT - EDIT_ROOM
ROOM_LABEL = f"leaves {EDIT_ROOM} for the installer's edits"

compose_text = (ROOT / 'docker-compose.hostinger.yml').read_text(encoding='utf-8')
char_count = len(compose_text)
byte_count = len(compose_text.encode('utf-8'))
print(
    f'docker-compose.hostinger.yml: {char_count} characters, {byte_count} bytes (budget {BUDGET})'
)
expect(f"under hPanel's {HPANEL_LIMIT} characters", char_count <= HPANEL_LIMIT)
expect(f'under {HPANEL_LIMIT} bytes too', byte_count <= HPANEL_LIMIT)
expect(f'{ROOM_LABEL}, counted in characters', char_count <= BUDGET)
expect(f'{ROOM_LABEL}, counted in bytes', byte_count <= BUDGET)

# Transport encodings. JSON the way JavaScript writes it keeps non-ASCII; the way PHP writes it by
# default turns non-ASCII into \uXXXX and every "/" into "\/". The surrounding quotes don't count.
json_plain = len(json.dumps(compose_text, ensure_ascii=False)) - 2
json_escaped = len(json.dumps(compose_text, ensure_ascii=True)) - 2 + compose_text.count('/')
print(
    f'JSON-encoded: {json_plain} (non-ASCII kept), {json_escaped} (non-ASCII and slashes escaped)'
)
# Base64 spends four characters per three bytes; a browser text box may also turn LF into CRLF.
base64_plain = len(base64.b64encode(compose_text.encode('utf-8')))
base64_crlf = len(base64.b64encode(compose_text.replace('\n', '\r\n').encode('utf-8')))
print(f'base64: {base64_plain}, with CRLF line ends: {base64_crlf}')
ENCODED_SIZES = (
    ('JSON-encoded', json_plain),
    ('JSON-encoded with non-ASCII and slashes escaped', json_escaped),
    ('base64-encoded', base64_plain),
    ('base64-encoded with CRLF line ends', base64_crlf),
)
for form, length in ENCODED_SIZES:
    expect(f'{ROOM_LABEL}, {form}', length <= BUDGET)

non_ascii = sorted({ch for ch in compose_text if ord(ch) > 127})
expect('ASCII only (an escaped non-ASCII character costs six)', not non_ascii)
if non_ascii:
    print('non-ASCII characters:', ''.join(non_ascii[:40]))

if FAIL:
    print('\nFAILED:', ', '.join(FAIL))
    print("Shorten comments in docker-compose.hostinger.yml; see this file's docstring.")
    sys.exit(1)
print('\nOK - test_hostinger_compose_size: all passed')
