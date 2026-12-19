"""Before the owner agrees, the install screen spells out what a pack's inbox channel can do.

    python tests/run.py pack_channel_consent

Offline. A pack zip is built in memory and run through the real `pack_install.soi` (the
/packs/inspect step); then the dashboard is checked for drawing the four powers from i18n.

Pinned here:
1. `soi` returns `channels` for a pack that declares `provides.channels`, and an empty list
   for one that does not.
2. packs.js draws the channel block from `d.channels`, with the four lines the maintainer
   asked for.
3. Every string the block uses exists in both vi.json and en.json.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import io
import json
import os
import tempfile
import zipfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pack-consent-')

import pack_install  # noqa: E402

failures = []


def expect(label, passed, note=''):
    detail = ('  [' + str(note)[:400] + ']') if note and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failures.append(label)


POWERS = ('inbox', 'customers', 'webhook', 'code')
CHANNEL_SOURCE = (
    "from channels import KenhSpec\nSPEC = KenhSpec(id='demo', nhan='Demo', kind='bot')\n"
)


def build_pack_zip(pack_id: str, channel_paths: list) -> bytes:
    """An in-memory pack zip; `channel_paths` become `provides.channels` entries."""
    provides = f'provides:\n  channels: [{", ".join(channel_paths)}]\n' if channel_paths else ''
    manifest = (
        f'format: naota-pack\nspec: 1\nid: {pack_id}\nversion: 1.0.0\n'
        f'name: {{vi: "{pack_id}", en: "{pack_id}"}}\ndescription: {{vi: "Thử"}}\n'
        f'compat: {{app: ">=0.1.0"}}\n' + provides
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(f'{pack_id}/naota-pack.yaml', manifest)
        for relative in channel_paths:
            archive.writestr(f'{pack_id}/{relative}', CHANNEL_SOURCE)
    return buffer.getvalue()


# ---- 1. inspect reports the channels a pack brings ----
with_channel = pack_install.soi(build_pack_zip('demo-chan', ['channels/demo.py']), 'demo-chan.zip')
expect('inspect succeeds', with_channel.get('ok'), with_channel)
expect(
    "inspect lists the pack's channels",
    with_channel.get('channels') == ['channels/demo.py'],
    with_channel.get('channels'),
)
without_channel = pack_install.soi(build_pack_zip('plain-pack', []), 'plain-pack.zip')
expect(
    'a pack without channels lists none',
    without_channel.get('ok') and without_channel.get('channels') == [],
    without_channel,
)

# ---- 2. the consent screen draws the block ----
packs_js = (DASHBOARD / 'packs.js').read_text(encoding='utf-8')
expect('consent screen reads d.channels', '(d.channels || [])' in packs_js)
expect(
    'consent screen lists the four powers',
    all(
        f'tw("store.inspect.channel.{power}")' in packs_js
        or f"tw('store.inspect.channel.{power}')" in packs_js
        for power in POWERS
    ),
)

# ---- 3. every string is translated ----
consent_keys = ['store.inspect.channel.' + name for name in ('title',) + POWERS]
for lang in ('vi', 'en'):
    strings = json.loads((DASHBOARD / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    missing = [key for key in consent_keys if not strings.get(key)]
    expect(f'{lang}.json has every channel consent string', not missing, missing)
    expect(
        f'{lang}.json title keeps the {{name}} slot',
        '{name}' in strings.get(consent_keys[0], ''),
    )

print()
print('FAILED: ' + ', '.join(failures) if failures else 'all ok')
raise SystemExit(1 if failures else 0)
