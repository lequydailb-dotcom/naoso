"""Store packs can ship an inbox channel (`provides.channels`) with no edit to `_MODULES` or icons.js.

    python tests/run.py pack_channels

Offline and serverless. Both the `packs` and the `channels` registries are the real ones; each
pack is written into a throwaway state dir and the ledger row that `pack_install` would have
stored is written by hand.

What must hold:
1. An enabled pack whose code the owner approved appends its channel after the built-in ones and
   marks it with the pack id.
2. Code gate: nothing loads from a pack that skipped the installer or whose code changed after
   approval.
3. Disabling or deleting the pack removes the channel from the registry and from `module()`.
4. A built-in channel id can never be taken over by a pack, and a module that crashes on import
   is simply absent.
5. In the manifest only `channels/<name>.py` inside the pack is accepted.
6. `logo_svg` reaches the dashboard only as a plain drawing; anything that could run code kills
   the whole logo.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import json
import os
import shutil
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp(prefix='naota-pack-channels-')
os.environ['NAOTA_STATE_DIR'] = STATE
PACKS_DIR = Path(STATE) / 'packs'

import packs  # noqa: E402
import channels  # noqa: E402
from plugins_host import _digest_thu_muc  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += '  [' + str(detail)[:400] + ']'
    print(line)
    if not passed:
        failures.append(label)


LOGO = '<rect width="24" height="24" rx="6" fill="#6366F1"/><path fill="#fff" d="M7 7h10L7 17h10"/>'


def channel_module(channel_id: str, tail: str = '', logo: str = LOGO) -> str:
    """Source of a minimal bot channel module, optionally with extra lines at the end."""
    spec_line = (
        f"SPEC = KenhSpec(id={channel_id!r}, nhan='Demo {channel_id}', kind='bot', "
        f"mau='#6366F1', logo_svg={logo!r})"
    )
    lines = [
        'from channels import KenhSpec',
        spec_line,
        'class Transport:',
        '    pass',
        'async def gui(*a, **k):',
        '    return True',
        "WEBHOOK_PATH = '/ext/demo/webhook'",
    ]
    return '\n'.join(lines) + '\n' + tail


def manifest(pack_id, channel_paths):
    listed = ', '.join(channel_paths)
    return (
        'format: naota-pack\n'
        'spec: 1\n'
        f'id: {pack_id}\n'
        'version: 1.0.0\n'
        f'name: {{vi: "{pack_id}", en: "{pack_id}"}}\n'
        'description: {vi: "Thử"}\n'
        'compat: {app: ">=0.1.0"}\n'
        'provides:\n'
        f'  channels: [{listed}]\n'
    )


def reload_all():
    packs.invalidate()
    channels.reload_registry()


def record_consent(pack_id, folder, approved, enabled):
    ledger = packs._so_cai_dat()
    if approved:
        ledger[pack_id] = {'enabled': enabled, 'code_digest': _digest_thu_muc(folder)}
    else:
        ledger.pop(pack_id, None)
    packs.LEDGER.write_text(json.dumps(ledger), encoding='utf-8')


def put_pack(pack_id: str, files: dict, provides: list, consent=True, enabled=True):
    """Write a pack folder plus its ledger row (or none), then reload the registries."""
    folder = PACKS_DIR / pack_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'naota-pack.yaml').write_text(manifest(pack_id, provides), encoding='utf-8')
    for relative, source in files.items():
        target = folder / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding='utf-8')
    record_consent(pack_id, folder, consent, enabled)
    reload_all()
    return folder


def demo_pack(**options):
    return put_pack(
        'demo-pack', {'channels/demo.py': channel_module('demo')}, DEMO_PATHS, **options
    )


def demo_absent():
    return channels.spec('demo') is None and channels.module('demo') is None


def dashboard_entries():
    return {entry['id']: entry for entry in channels.cho_giao_dien()}


DEMO_PATHS = ['channels/demo.py']

builtin_ids = set(channels.ids())
check(
    'the built-in registry loads with no pack at all',
    'telegram' in builtin_ids and 'zalo' in builtin_ids,
    builtin_ids,
)

# ---- 1. approved and enabled: appended last, marked with the pack ----------------------------
demo_pack()
demo_spec = channels.spec('demo')
check('the pack channel is registered', demo_spec is not None, channels.ids())
check(
    'the pack channel follows the built-in ones',
    list(channels.ids())[-1] == 'demo',
    channels.ids(),
)
check(
    'the pack channel is marked with its pack id',
    demo_spec is not None and demo_spec.pack == 'demo-pack',
)
check(
    'a Transport class makes the pack channel bot-capable',
    demo_spec is not None and demo_spec.nl('bot'),
)
check(
    'module() hands back the pack module itself',
    getattr(channels.module('demo'), 'WEBHOOK_PATH', '') == '/ext/demo/webhook',
)
listing = dashboard_entries()
demo_entry = listing.get('demo', {})
check(
    'the dashboard entry includes logo_svg and the pack id',
    demo_entry.get('logo_svg', '').startswith('<rect')
    and listing['demo'].get('pack') == 'demo-pack',
    listing.get('demo'),
)
check(
    'built-in channels report an empty logo_svg and pack',
    listing['telegram']['logo_svg'] == '' and listing['telegram']['pack'] == '',
)

# ---- 2. code gate ---------------------------------------------------------------------------
demo_folder = put_pack('demo-pack', {}, DEMO_PATHS)
(demo_folder / 'channels' / 'demo.py').write_text(
    channel_module('demo', tail='X = 1\n'), encoding='utf-8'
)
reload_all()
check(
    'code edited after approval: the channel stays out',
    channels.spec('demo') is None,
    channels.ids(),
)
demo_pack(consent=False)
check('pack copied in by hand, no ledger row: the channel stays out', channels.spec('demo') is None)

# ---- 3. disable, enable, delete ------------------------------------------------------------
demo_pack(enabled=False)
check('disabled pack: the channel and its module are gone', demo_absent())
demo_pack()
check('re-enabled pack: the channel is back', channels.spec('demo') is not None)
shutil.rmtree(PACKS_DIR / 'demo-pack')
reload_all()
check('deleted pack: the channel and its module are gone', demo_absent())

# ---- 4. built-in ids are protected, a crashing module is skipped ---------------------------
telegram_module = channels.module('telegram')
hostile_files = {
    'channels/telegram.py': channel_module('telegram'),
    'channels/boom.py': "raise RuntimeError('boom')\n",
    'channels/ok2.py': channel_module('ok2'),
}
put_pack('evil-pack', hostile_files, list(hostile_files))
check(
    'a pack cannot take over a built-in channel',
    channels.module('telegram') is telegram_module and channels.spec('telegram').pack == '',
    channels.spec('telegram'),
)
check(
    'a crashing module does not stop the rest from loading',
    channels.spec('ok2') is not None and set(builtin_ids) <= set(channels.ids()),
    channels.ids(),
)

# ---- 5. manifest path rules ----------------------------------------------------------------
candidate_paths = [
    'channels/x.py',
    '../x.py',
    'channels/../../x.py',
    'plugins/x.py',
    'channels/Bad.py',
    'channels/sub/x.py',
    5,
]
path_errors = []
accepted = packs._check_channels(
    {'provides': {'channels': candidate_paths}}, PACKS_DIR / 'nope', path_errors
)
check(
    'only channels/<name>.py survives the manifest check',
    accepted in ([], ['channels/x.py']),
    accepted,
)
check('each rejected manifest path is reported', len(path_errors) >= 5, path_errors)

# ---- 6. logo sanitising --------------------------------------------------------------------
check('a plain drawing is kept', channels._clean_svg(LOGO).startswith('<rect'))
UNSAFE_LOGOS = (
    '<script>alert(1)</script>',
    '<path onload="x()" d="M0 0"/>',
    '<a href="x"><path d="M0 0"/></a>',
    '<path fill="url(http://x/y)" d="M0 0"/>',
    '<foreignObject/>',
    '<path d="M0 0" style="x"/>',
    '<image href="data:image/png;base64,AA"/>',
    '<use href="#a"/>',
    '<path d="M0 0"',
    'x' * 9000,
)
for unsafe in UNSAFE_LOGOS:
    check('unsafe logo removed: ' + unsafe[:40], channels._clean_svg(unsafe) == '')
put_pack(
    'svg-pack',
    {'channels/svgx.py': channel_module('svgx', logo='<path d="M0 0" onclick="x()"/>')},
    ['channels/svgx.py'],
)
check(
    'an unsafe logo never gets to the dashboard',
    dashboard_entries()['svgx']['logo_svg'] == '',
)

print()
print('FAILED: ' + ', '.join(failures) if failures else 'all ok')
raise SystemExit(1 if failures else 0)
