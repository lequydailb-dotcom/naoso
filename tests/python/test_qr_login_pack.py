"""QR sign-in declared by a Store pack connector (`auth.login`, qr_login.py).

    python tests/run.py qr_login_pack      (no network; a tiny Python script plays the sign-in helper)

What is pinned down:
1. packs: a QR connector shipped in a pack is only accepted with auth.login.args, stdio transport,
   isolate_home and warnings.
2. public_catalog: such a connector is flagged `qr_login` and carries its warnings; with an English UI the
   pack's own English text replaces name, risk and warnings; Zalo keeps its separate path (`qr_login` false).
3. qr_login: the QR text from the helper is turned into a PNG; a login makes ONE connection whose HOME is the
   helper's HOME and that remembers the account id; signing the same account in again is refused (with how to
   sign in again) and the new session folder is deleted; an error event or a cancel ends the sign-in and deletes
   the folder; cancel also kills the helper's child (npx runs node under it); a data URL that is not a plain
   base64 image is thrown away; a pack nobody consented to cannot start a sign-in, Python inside it or not."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = Path(tempfile.mkdtemp(prefix='naota-qr-login-'))
os.environ['NAOTA_STATE_DIR'] = str(STATE_DIR)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import localefmt  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_store  # noqa: E402
import packs  # noqa: E402
import qr_login  # noqa: E402
from plugins_host import _digest_thu_muc  # noqa: E402

failures = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note)[:400] + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


CONNECTOR_ID = 'demo-qr'
PACKS_DIR = STATE_DIR / 'packs'
HOMES_DIR = STATE_DIR / 'connector-home'

# Plays `naota-whatsapp login --json`: speaks the JSON-lines protocol and drops a
# "session" file into its HOME. The first argument picks a scenario.
FAKE_HELPER = STATE_DIR / 'fake_login.py'
FAKE_HELPER.write_text(
    r"""
import json
import os
import sys
import time

scenario = sys.argv[1]
home = os.path.expanduser("~")


def send(event):
    print(json.dumps(event), flush=True)


print("npm progress noise", flush=True)
if scenario == "error":
    send({"event": "error", "message": "phone refused"})
    sys.exit(1)
if scenario == "badurl":
    send({"event": "qr", "dataUrl": 'data:image/png,"><img src=x onerror=alert(1)>'})
    time.sleep(60)
    sys.exit(0)
send({"event": "qr", "text": "2@fake-qr-payload,abc,def"})
if scenario == "hang":
    time.sleep(60)
    sys.exit(0)
if scenario == "launcher":
    # Like npx: the real helper is a CHILD that holds the pipe while this parent just waits.
    import subprocess
    child_code = "import os,time,sys; open(sys.argv[1],'w').write(str(os.getpid())); time.sleep(60)"
    child = subprocess.Popen([sys.executable, "-c", child_code, os.path.join(home, "child.pid")])
    child.wait()
    sys.exit(0)
time.sleep(0.8)
send({"event": "scanned"})
time.sleep(0.8)
open(os.path.join(home, "session.json"), "w").write("{}")
send({"event": "login", "id": "84900000001", "name": "Thu Test"})
""",
    encoding='utf-8',
)


def qr_connector(scenario='ok', **overrides):
    """The connector JSON a pack would ship; an override of None removes that key."""
    connector = {
        'id': CONNECTOR_ID,
        'name': 'Demo QR',
        'category': 'Nhắn tin',
        'description': 'Thử',
        'transport': 'stdio',
        'command': sys.executable,
        'args': [str(FAKE_HELPER), 'mcp'],
        'isolate_home': True,
        'auth': {
            'type': 'qr',
            'login': {'args': [str(FAKE_HELPER), scenario], 'timeout_s': 60},
            'fields': [],
            'warnings': ['Không chính thức.', 'Có thể bị khoá số.'],
        },
        'risk': 'Rủi ro gốc',
        'i18n': {
            'en': {
                'name': 'Demo QR EN',
                'risk': 'Original risk EN',
                'warnings': ['Unofficial.', 'May be banned.'],
            }
        },
    }
    for key, value in overrides.items():
        if value is None:
            connector.pop(key, None)
        else:
            connector[key] = value
    return connector


def install_pack(pack_id, connector, consent=True, with_code=False):
    """Write a pack holding one connector and record (or withhold) the owner's consent."""
    pack_dir = PACKS_DIR / pack_id
    (pack_dir / 'connectors').mkdir(parents=True, exist_ok=True)
    (pack_dir / 'naota-pack.yaml').write_text(
        f'format: naota-pack\nspec: 1\nid: {pack_id}\nversion: 1.0.0\n'
        f'name: {{vi: "{pack_id}", en: "{pack_id}"}}\ndescription: {{vi: "Thử"}}\n'
        f'provides:\n  connectors: [connectors/c.json]\n',
        encoding='utf-8',
    )
    (pack_dir / 'connectors' / 'c.json').write_text(json.dumps(connector), encoding='utf-8')
    if with_code:
        (pack_dir / 'plugins' / 'x').mkdir(parents=True, exist_ok=True)
        (pack_dir / 'plugins' / 'x' / 'plugin.py').write_text('X = 1\n', encoding='utf-8')
    ledger = packs._so_cai_dat()
    if consent:
        ledger[pack_id] = {'enabled': True, 'code_digest': _digest_thu_muc(pack_dir)}
    else:
        ledger.pop(pack_id, None)
    packs.LEDGER.write_text(json.dumps(ledger), encoding='utf-8')
    packs.invalidate()
    try:
        mcp_catalog.invalidate()
    except AttributeError:
        pass
    return pack_dir


def remove_pack(pack_id):
    shutil.rmtree(PACKS_DIR / pack_id)


def load_error(pack_id):
    return next((p.get('error') or '' for p in packs._quet()[0] if p['id'] == pack_id), '')


def wait_for_state(session_id, states, seconds=15):
    deadline = time.time() + seconds
    status = qr_login.status(session_id)
    while time.time() < deadline and status['state'] not in states:
        time.sleep(0.1)
        status = qr_login.status(session_id)
    return status


def qr_connections():
    return [c for c in mcp_store.resolved(enabled_only=False) if c['connector_id'] == CONNECTOR_ID]


def session_homes(name_part):
    return [home for home in HOMES_DIR.iterdir() if name_part in home.name]


# ---- 1. Pack rules for a QR connector ----
for reason, overrides in (
    ('no auth.login', {'auth': {'type': 'qr', 'warnings': ['x']}}),
    ('no isolate_home', {'isolate_home': None}),
    ('http transport', {'transport': 'http'}),
    ('no warnings', {'auth': {'type': 'qr', 'login': {'args': ['a']}}}),
):
    install_pack('bad-qr', qr_connector(**overrides))
    expect(
        f'pack QR connector refused: {reason}',
        mcp_catalog.get(CONNECTOR_ID) is None and load_error('bad-qr'),
        load_error('bad-qr'),
    )
remove_pack('bad-qr')

install_pack('good-qr', qr_connector())
loaded = mcp_catalog.get(CONNECTOR_ID)
expect(
    'pack QR connector with auth.login loads',
    loaded is not None and loaded.get('_pack') == 'good-qr',
    load_error('good-qr'),
)
expect(
    'it starts read-only like every pack connector',
    (loaded or {}).get('default_perm') == 'readonly',
)


# ---- 2. What the dashboard receives ----
def catalog_by_id():
    return {card['id']: card for card in mcp_catalog.public_catalog()}


cards = catalog_by_id()
expect(
    'dashboard: qr_login true and warnings listed',
    cards[CONNECTOR_ID]['qr_login'] is True
    and cards[CONNECTOR_ID]['warnings'] == ['Không chính thức.', 'Có thể bị khoá số.'],
    cards.get(CONNECTOR_ID),
)
expect('dashboard: Zalo keeps its own QR path', cards.get('zalo', {}).get('qr_login') is False)
real_ui_language = localefmt.ngon_ngu_giao_dien
localefmt.ngon_ngu_giao_dien = lambda: 'en'
try:
    english_cards = catalog_by_id()
finally:
    localefmt.ngon_ngu_giao_dien = real_ui_language
english = english_cards[CONNECTOR_ID]
expect(
    "English UI: the pack's own translation replaces name, risk and warnings",
    english['name'] == 'Demo QR EN'
    and english['risk'] == 'Original risk EN'
    and english['warnings'] == ['Unofficial.', 'May be banned.'],
    english_cards.get(CONNECTOR_ID),
)
expect('Vietnamese UI keeps the original text', cards[CONNECTOR_ID]['name'] == 'Demo QR')

# ---- 3. The sign-in itself ----
png_url = qr_login.qr_png('2@hello')
expect(
    'a QR payload becomes a PNG data URL',
    png_url.startswith('data:image/png;base64,') and len(png_url) > 200,
)

# A clean first sign-in.
first = qr_login.start(CONNECTOR_ID, '')
expect('sign-in starts', first.get('ok') is True, first)
status = wait_for_state(first['sid'], ('qr', 'scanned', 'done', 'error'))
expect(
    "the helper's QR text is shown as a PNG",
    status['state'] in ('qr', 'scanned', 'done')
    and (status['state'] != 'qr' or status['qr'].startswith('data:image/png')),
    status,
)
status = wait_for_state(first['sid'], ('done', 'error'))
expect('login creates the connection', status['state'] == 'done' and status['conn_id'], status)
connections = qr_connections()
expect('exactly one connection', len(connections) == 1, connections)
helper_home = ((connections[0].get('config') or {}).get('home_dir') if connections else '') or ''
expect(
    'connection remembers the account id',
    connections and connections[0]['config'].get('account_id') == '84900000001',
)
expect(
    'the MCP runs in the HOME the helper signed in to',
    connections
    and connections[0]['env'].get('HOME') == helper_home
    and (Path(helper_home) / 'session.json').is_file(),
    connections and connections[0]['env'],
)
expect(
    'label falls back to the name the helper reported',
    connections and connections[0]['label'] == 'Thu Test',
)

# The same phone number once more.
again = qr_login.start(CONNECTOR_ID, 'again')
status = wait_for_state(again['sid'], ('done', 'error'))
time.sleep(0.5)
expect(
    'the same account again is refused, saying how to sign in again',
    status['state'] == 'error'
    and ('Kết nối' in status['error'] or 'Connections' in status['error'])
    and len(qr_connections()) == 1,
    status,
)
leftover = session_homes('again')
expect("the duplicate's fresh session folder is removed", not leftover, leftover)

# The helper reports an error.
install_pack('good-qr', qr_connector(scenario='error'))
failed = qr_login.start(CONNECTOR_ID, 'err')
status = wait_for_state(failed['sid'], ('done', 'error'))
time.sleep(0.3)
expect(
    'an error event ends the sign-in with its message',
    status['state'] == 'error' and 'phone refused' in status['error'],
    status,
)
expect('and its session folder is removed', not session_homes('-err-'))

# The owner cancels while the QR is on screen.
install_pack('good-qr', qr_connector(scenario='hang'))
hanging = qr_login.start(CONNECTOR_ID, 'hang')
wait_for_state(hanging['sid'], ('qr',))
qr_login.cancel(hanging['sid'])
status = wait_for_state(hanging['sid'], ('error',), 5)
time.sleep(1.0)
expect(
    'cancel stops the helper',
    status['state'] == 'error' and qr_login._sessions[hanging['sid']]['proc'].poll() is not None,
    status,
)
expect('and removes its session folder', not session_homes('-hang-'))


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie still answers kill(0), so look at its state letter
        return Path(f'/proc/{pid}/stat').read_text().split(')')[-1].split()[0] != 'Z'
    except OSError:
        return True


if os.name != 'nt':
    install_pack('good-qr', qr_connector(scenario='launcher'))
    launched = qr_login.start(CONNECTOR_ID, 'launch')
    pid_file = None
    deadline = time.time() + 10
    while time.time() < deadline and not pid_file:
        found = [home / 'child.pid' for home in session_homes('-launch-')]
        found = [path for path in found if path.is_file()]
        pid_file = found[0] if found else None
        time.sleep(0.1)
    child_pid = int(pid_file.read_text()) if pid_file else 0
    qr_login.cancel(launched['sid'])
    time.sleep(1.5)
    expect(
        "cancel also stops the helper's CHILD (what npx starts), not only the launcher",
        child_pid and not process_alive(child_pid),
        child_pid,
    )

# A data URL crafted to break out of <img src>.
install_pack('good-qr', qr_connector(scenario='badurl'))
crafted = qr_login.start(CONNECTOR_ID, 'bad')
time.sleep(1.5)
expect(
    'a data URL that is not a plain base64 image is ignored (it would land in <img src>)',
    qr_login.status(crafted['sid'])['qr'] == '',
    qr_login.status(crafted['sid']),
)
qr_login.cancel(crafted['sid'])
expect(
    'an endless timeout_s falls back to the default',
    qr_login._timeout({'timeout_s': float('inf')}) == qr_login.DEFAULT_TIMEOUT_S
    and qr_login._timeout({'timeout_s': 5}) == qr_login.MIN_TIMEOUT_S,
)

# Packs nobody agreed to may not start a sign-in.
remove_pack('good-qr')
install_pack('nocode-qr', qr_connector(), consent=False)
refused = qr_login.start(CONNECTOR_ID, 'x')
expect(
    'a pack dropped in by hand (no consent), even with no Python, cannot start a sign-in',
    refused.get('ok') is False and 'nocode-qr' in refused.get('error', ''),
    refused,
)
remove_pack('nocode-qr')
install_pack('code-qr', qr_connector(), consent=False, with_code=True)
refused = qr_login.start(CONNECTOR_ID, 'x')
expect(
    'a pack with code nobody agreed to cannot start a sign-in',
    refused.get('ok') is False and 'code-qr' in refused.get('error', ''),
    refused,
)
expect(
    'a connector without auth.login is refused by qr_login',
    qr_login.start('zalo').get('ok') is False,
)

print()
print(f'{len(failures)} failed' if failures else 'all passed')
sys.exit(1 if failures else 0)
