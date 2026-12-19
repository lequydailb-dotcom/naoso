"""Fixes for the medium-severity findings of the 2026-11-05 audit. Run by hand or in CI:

    python tests/python/test_va_bao_mat_trung_binh_2026_11_05.py

No network.

  7. A pack that declares `replaces:` takes over the old pack's "on" state only when it is the
     official store release of that id (its sha256 listed in the default store index), never
     for a zip from anywhere else.
  8. The Origin check separates localhost ports (a page on localhost:3000 may not POST to or
     open a WebSocket on localhost:7777), and the CORS opening that let any localhost origin
     read the API is off unless NAOTA_DEV_CORS=1.
  9. A manual run of docker-publish.yml publishes from main only.
 12. A share link for a note at the brain root stops serving media from inbox/, memory/ or
     dot folders.
 13. Custom connector tools named forward_*, share_*, trash_*, transfer_* and the like count
     as writes, not reads.
"""

import os
import sys
import tempfile

_STATE = tempfile.mkdtemp(prefix='naota-audit-mid-')
_BRAINS = tempfile.mkdtemp(prefix='naota-audit-mid-brains-')
os.environ.update(NAOTA_STATE_DIR=_STATE, BRAINS_DIR=_BRAINS)
os.environ.pop('NAOTA_DEV_CORS', None)

from _paths import ROOT, SERVER  # noqa: E402,F401
from pathlib import Path  # noqa: E402

_fails = []


def check(name, cond, extra=''):
    if cond:
        print('ok   ' + name)
        return
    _fails.append(name)
    print('FAIL ' + name + (f'  {extra}' if extra else ''))


def source(*parts):
    return Path(*parts).read_text(encoding='utf-8')


# --- 7. replaces: the "on" state carries over only for the official store release ---
import pack_install  # noqa: E402
import packs_store  # noqa: E402

SHA = 'ab' * 32
index_doc = {'packs': [{'id': 'naota.gate', 'download': {'sha256': SHA}}]}
packs_store._doc_cache = lambda: index_doc


def official_store():
    return packs_store.STORE_MAC_DINH


packs_store.url_kho = official_store
turn_on = pack_install._bat_sau_cai
ON = {'enabled': True}
OFF = {'enabled': False}
check("7. the owner's own switch always wins", turn_on(True, OFF, 'x.y', '00') is True)
check(
    "7. official release of the id inherits the old pack's 'on'",
    turn_on(False, ON, 'naota.gate', SHA) is True,
)
check(
    '7. same id but another zip (hash not in the index) stays off',
    turn_on(False, ON, 'naota.gate', 'cd' * 32) is False,
)
check(
    "7. an id the store does not list (third-party 'replaces: naota.zalo') stays off",
    turn_on(False, ON, 'evil.zalo', SHA) is False,
)
check('7. nothing to inherit stays off', turn_on(False, OFF, 'naota.gate', SHA) is False)
packs_store.url_kho = lambda: 'https://example.com/index.json'
check(
    '7. a custom store URL does not count as official',
    turn_on(False, ON, 'naota.gate', SHA) is False,
)
packs_store.url_kho = official_store
installer = source(SERVER, 'pack_install.py')
check(
    '7. both the ledger and the reply use the new rule',
    'enabled = _bat_sau_cai(enable, takeover, pack_id, sha)' in installer
    and installer.count("'enabled': enabled,") == 2
    and 'or thay["enabled"]' not in installer
    and "or takeover['enabled']" not in installer,
)
check(
    '7. the consent screen names the replaced packs',
    'store.inspect.replaces.body' in source(ROOT, 'dashboard', 'packs.js'),
)

# --- 8. localhost ports in the Origin check, and the CORS opening ---
import web_security as w  # noqa: E402

w.invalidate()


def status(decision):
    """The refusal code, or 0 when the request passes."""
    return (decision or (0,))[0]


check(
    '8. same origin still passes',
    w.csrf_decision('POST', 'localhost:7777', 'http://localhost:7777', False) is None,
)
check(
    '8. localhost:3000 posting to localhost:7777 is refused',
    status(w.csrf_decision('POST', 'localhost:7777', 'http://localhost:3000', False)) == 403,
)
check(
    '8. ... with a password too',
    status(w.csrf_decision('POST', '127.0.0.1:7777', 'http://127.0.0.1:5173', True)) == 403,
)
passing = [
    (
        '8. localhost vs 127.0.0.1 on the same port is still this server',
        ('127.0.0.1:7777', 'http://localhost:7777', True),
    ),
    (
        '8. default ports match (Host without port, Origin http://localhost)',
        ('localhost', 'http://localhost', False),
    ),
    ('8. https default port matches', ('localhost', 'https://localhost:443', False)),
    ('8. IPv6 loopback same port passes', ('[::1]:7777', 'http://[::1]:7777', False)),
]
for label, (host, origin, has_password) in passing:
    check(label, w.csrf_decision('POST', host, origin, has_password) is None)
check(
    '8. a WebSocket from another localhost port is refused',
    status(w.ws_decision('localhost:7777', 'http://localhost:5173', False)) == 403,
)
check(
    '8. a WebSocket from the dashboard itself passes',
    w.ws_decision('localhost:7777', 'http://localhost:7777', False) is None,
)
check(
    '8. a public domain behind a proxy is unaffected',
    w.csrf_decision('POST', 'naota.example.com', 'https://naota.example.com', True) is None,
)

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

cors_layers = [
    m for m in main.app.user_middleware if getattr(m.cls, '__name__', '') == 'CORSMiddleware'
]
check('8. no CORS opening for other localhost ports by default', not cors_layers)

# --- 9. docker-publish runs from main only ---
workflow = source(ROOT, '.github', 'workflows', 'docker-publish.yml')
check(
    '9. a manual run publishes only from main',
    "if: github.event_name != 'workflow_dispatch' || github.ref == 'refs/heads/main'" in workflow,
)

# --- 12. share assets skip the private zones ---
BRAIN = Path(_BRAINS, 'brain')
PNG = b'\x89PNG\r\n\x1a\n' + b'0' * 20
MEDIA = (
    'inbox/telegram/photo_101.jpg',
    'memory/x.png',
    '.claude/y.png',
    'attachments/a.png',
    'anh/b.png',
)
for rel in MEDIA:
    target = BRAIN / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(PNG)
(BRAIN / 'ghi-chu.md').write_text('# T\n\n![a](attachments/a.png)\n', encoding='utf-8')
(BRAIN / 'inbox' / 'telegram' / 'ghi.md').write_text(
    '# T\n\n![p](photo_101.jpg)\n', encoding='utf-8'
)
client = TestClient(main.app, base_url='http://localhost')


def share(note):
    made = client.post('/share/create', json={'brain': str(BRAIN), 'path': note})
    return made.json().get('token', '')


def asset(token, rel):
    return client.get(f'/s/{token}/asset', params={'p': rel}).status_code


root_token = share('ghi-chu.md')
check('12. share link created', bool(root_token))
for label, rel, code in (
    ('12. attachments image still served', 'attachments/a.png', 200),
    ('12. an ordinary image next to the note still served', 'anh/b.png', 200),
    ('12. inbox/ photo refused', 'inbox/telegram/photo_101.jpg', 404),
    ('12. memory/ media refused', 'memory/x.png', 404),
    ('12. dot folder media refused', '.claude/y.png', 404),
):
    check(label, asset(root_token, rel) == code)
inbox_token = share('inbox/telegram/ghi.md')
check(
    '12. a note shared from inside inbox/ still shows its own image',
    bool(inbox_token) and asset(inbox_token, 'photo_101.jpg') == 200,
)

# --- 13. write hints ---
import mcp_catalog  # noqa: E402

WRITERS = (
    'forward_email',
    'share_file',
    'trash_message',
    'transfer_funds',
    'archive_thread',
    'revoke_token',
)
for name in WRITERS:
    check(
        f"13. custom connector '{name}' counts as write", mcp_catalog.classify({}, name) == 'write'
    )
for name in ('get_events', 'list_messages', 'search_threads', 'read_file'):
    check(f"13. '{name}' still reads", mcp_catalog.classify({}, name) == 'read')
declared = {'tool_meta': {'read': ['share_*']}}
check(
    "13. a catalog connector's declared read list still wins",
    mcp_catalog.classify(declared, 'share_list') == 'read',
)

print()
if _fails:
    print(f'FAIL {len(_fails)} test: ' + ', '.join(_fails))
    sys.exit(1)
print('TẤT CẢ PASS')
