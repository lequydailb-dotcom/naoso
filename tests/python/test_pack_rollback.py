"""A Store pack can go back to the version that ran before its last update.

    python tests/run.py pack_rollback      (no network: pack zips are built in memory)

Guarded:
  1. An update keeps the replaced version aside (`packs-previous/<id>/`), with the ledger row it
     ran with; a first install or the same zip installed again keeps nothing.
  2. Going back swaps the two: the old code and version run again, the newer one is kept, and
     going back once more returns to the newer one. The on/off switch stays as the owner left it.
  3. A kept copy whose code changed on disk is refused (not the code the owner agreed to).
  4. An update whose new version does not load puts the running version back by itself.
  5. Uninstalling a pack drops its kept copy.
  6. The route and the Store card: `previous_version` on the card, "Back to <version>" button.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import io
import json
import os
import sys
import tempfile
import zipfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pack-rollback-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import pack_install  # noqa: E402
import pack_rollback  # noqa: E402
import packs  # noqa: E402

fails = []


def check(name, cond, extra=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (f'  [{str(extra)[:400]}]' if extra and not cond else '')
    )
    if not cond:
        fails.append(name)


PID = 'demo-rollback'


def make_zip(version: str, answer: str, compat: str = '>=0.1.0') -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr(
            f'{PID}/naota-pack.yaml',
            f'format: naota-pack\nspec: 1\nid: {PID}\nversion: {version}\n'
            f'name: {{vi: "Gói thử", en: "Demo pack"}}\ndescription: {{vi: "Thử"}}\n'
            f'compat: {{app: "{compat}"}}\n',
        )
        z.writestr(f'{PID}/plugins/demo_tool/plugin.py', f'ANSWER = {answer!r}\n')
    return buf.getvalue()


def install(data: bytes, enable: bool = True) -> dict:
    seen = pack_install.soi(data, f'{PID}.zip')
    if not seen.get('ok'):
        return seen
    sha = seen.get('sha256') or seen.get('staging_id')
    return pack_install.cai(sha, sha, enable=enable)


def running_answer() -> str:
    path = packs.PACKS_DIR / PID / 'plugins' / 'demo_tool' / 'plugin.py'
    return path.read_text(encoding='utf-8').strip()


r = install(make_zip('1.0.0', 'one'))
check('first install', r.get('ok'), r)
check('a first install keeps no previous version', pack_rollback.previous_of(PID) is None)

r = install(make_zip('1.0.0', 'one'))
check(
    'the same zip installed again keeps nothing',
    r.get('ok') and pack_rollback.previous_of(PID) is None,
    r,
)

r = install(make_zip('2.0.0', 'two'))
check('update to 2.0.0', r.get('ok') and running_answer() == "ANSWER = 'two'", r)
prev = pack_rollback.previous_of(PID) or {}
check('the update kept 1.0.0 aside', prev.get('version') == '1.0.0', prev)

# The owner switched the pack off after the update: going back must not turn it on.
pack_install.dat_bat_tat(PID, False)
r = pack_rollback.restore(PID)
row = pack_install.doc_so().get(PID) or {}
check('going back runs the old code again', r.get('ok') and running_answer() == "ANSWER = 'one'", r)
check(
    'the ledger names the old version and its code',
    row.get('version') == '1.0.0'
    and row.get('code_digest') == pack_install._digest_ma(packs.PACKS_DIR / PID),
    row,
)
check('the on/off switch stays as the owner left it', row.get('enabled') is False, row)
check(
    'the newer version is now the kept one', (r.get('previous') or {}).get('version') == '2.0.0', r
)

r = pack_rollback.restore(PID)
check(
    'pressed again, it goes forward to 2.0.0',
    r.get('ok')
    and running_answer() == "ANSWER = 'two'"
    and (pack_install.doc_so().get(PID) or {}).get('version') == '2.0.0',
    r,
)

# A kept copy changed on disk is not the code the owner agreed to.
kept_plugin = pack_rollback.PREVIOUS_DIR / PID / 'plugins' / 'demo_tool' / 'plugin.py'
kept_plugin.write_text("ANSWER = 'tampered'\n", encoding='utf-8')
r = pack_rollback.restore(PID)
check(
    'a kept copy whose code changed is refused',
    not r.get('ok') and r.get('code') == 'changed' and running_answer() == "ANSWER = 'two'",
    r,
)
kept_plugin.write_text("ANSWER = 'one'\n", encoding='utf-8')

# A new version that does not load here: the running version comes back on its own.
pack_install.dat_bat_tat(PID, True)
staged = pack_install.soi(make_zip('3.0.0', 'three'), f'{PID}.zip')
check('the broken release passes inspection', staged.get('ok'), staged)
real_installed = packs.installed


def broken_installed():
    out = []
    for item in real_installed():
        if item.get('id') == PID and item.get('version') == '3.0.0':
            item = dict(item, ok=False, error='demo load error')
        out.append(item)
    return out


packs.installed = broken_installed
sha = staged.get('sha256') or staged.get('staging_id')
r = pack_install.cai(sha, sha, enable=True)
packs.installed = real_installed
check('a failed update says so', not r.get('ok') and r.get('code') == 'update_rolled_back', r)
check(
    'and the version in use runs again',
    running_answer() == "ANSWER = 'two'"
    and (pack_install.doc_so().get(PID) or {}).get('version') == '2.0.0',
)

# Route and card.
import routes.packs as packs_routes  # noqa: E402

src = (SERVER / 'routes' / 'packs.py').read_text(encoding='utf-8')
check('the route exists', '/packs/restore-previous' in src and 'pack_rollback.restore' in src)
check('the Store card gets previous_version', 'previous_version' in src)
js = (DASHBOARD / 'packs.js').read_text(encoding='utf-8')
check(
    'the card draws "Back to <version>"',
    'store.btn.back_to' in js and '/packs/restore-previous' in js,
)
for lang in ('vi', 'en'):
    d = json.loads((DASHBOARD / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    miss = [
        k
        for k in (
            'store.btn.back_to',
            'store.btn.back_hint',
            'store.back_confirm',
            'store.back_failed',
        )
        if not d.get(k)
    ]
    check(f'{lang}.json has every rollback string', not miss, miss)

# Uninstall drops the kept copy.
r = asyncio.run(pack_install.go(PID))
check('uninstall works', r.get('ok'), r)
check(
    'and leaves no kept copy behind',
    pack_rollback.previous_of(PID) is None and not (pack_rollback.PREVIOUS_DIR / PID).exists(),
)

print()
if fails:
    print(f'FAIL - test_pack_rollback: {len(fails)} check(s) failed')
    sys.exit(1)
print('OK - test_pack_rollback: all pass')
