"""Installing a pack from a .zip: inspect first, ask, only then place it in the store,
and remove it cleanly.

    python tests/run.py cai_go_goi

No pytest, no network, and the real pack store is never touched.

A zip from a stranger is hostile data until shown otherwise. Three groups of
behaviour are guarded:

1. **Zip rules.** Path traversal, absolute paths, symlinks, executable bits, zip
   bombs, sensitive file names. Each rule was a real hole somewhere, not a
   hypothetical. Symlinks matter most: `zipfile` does NOT block them, so a member
   called `plugin.py` pointing at `.secret_key` would be served back intact by
   every file-reading endpoint.

2. **The two-step flow.** `soi()` opens and checks the file but places NOTHING in
   the store; `cai()` only proceeds when the caller hands back the exact
   `sha256` that was shown. That binding makes what the user read on screen the
   very thing that gets installed, with no window for the content to change in
   between.

3. **Clean removal.** The pack folder disappears, the install ledger drops the
   row, and connections created from the pack's connectors are deleted WITH it,
   since a dead connection row still leaves its credentials on disk.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import io
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

import mcp_catalog
import pack_install
import packs

_failed_names = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failed_names.append(name)


MANIFEST = (
    'format: naota-pack\nspec: 1\nid: {pid}\nversion: 1.0.0\n'
    'name: {{vi: "Gói thử", en: "Test pack"}}\ncompat: {{app: ">=0.1.0"}}\n'
    'provides:\n  connectors: [connectors/demo.yaml]\n'
)
CONNECTOR = (
    'id: {cid}\nname: Demo\nicon: assets/x.png\ncategory: Bán hàng\n'
    'description: Connector thử.\ntransport: http\nurl: https://vi-du.dev/mcp\n'
    'auth: {{type: apikey, fields: [{{key: api_key, label: "API key"}}]}}\n'
    'tool_meta: {{read: [demo_list]}}\ndefault_perm: full\n'
)
SYMLINK_MODE = 0o120777 << 16  # S_IFLNK in the zip's external attributes


def pack_zip(pid='acme.thu', cid='acme-thu-con', wrapper='', extra=None, manifest=None):
    """Build a pack zip in memory. `wrapper` mimics the top folder a GitHub
    zipball puts around everything."""
    buffer = io.BytesIO()
    prefix = (wrapper + '/') if wrapper else ''
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(
            prefix + 'naota-pack.yaml',
            manifest if manifest is not None else MANIFEST.format(pid=pid),
        )
        archive.writestr(prefix + 'connectors/demo.yaml', CONNECTOR.format(cid=cid))
        archive.writestr(prefix + 'assets/x.png', b'\x89PNG\r\n')
        for name, content in (extra or {}).items():
            escapes = name.startswith(('/', '..'))
            archive.writestr(name if escapes else prefix + name, content)
    return buffer.getvalue()


def raw_zip(members, symlink=None, bomb=False):
    """A zip with exactly the given members, an optional symlink (name, target),
    and optionally a highly compressible 2 MB file."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
        if symlink:
            link = zipfile.ZipInfo(symlink[0])
            link.external_attr = SYMLINK_MODE
            archive.writestr(link, symlink[1])
        if bomb:
            archive.writestr('phinh.txt', 'A' * (2 * 1024 * 1024))
    return buffer.getvalue()


def refresh_caches() -> None:
    packs.invalidate()
    mcp_catalog._cache.update(sig=None, by_id={})


def store_is_empty():
    return not any(packs.PACKS_DIR.iterdir())


def no_trash_left():
    return not [entry for entry in packs.PACKS_DIR.iterdir() if entry.name.startswith('.trash')]


def staging_folder(sha256):
    return pack_install.staging_dir(pack_install.STAGING, sha256)


with tempfile.TemporaryDirectory() as work_dir:
    tmp = Path(work_dir)
    original_paths = (packs.PACKS_DIR, pack_install.LEDGER, pack_install.STAGING)
    packs.PACKS_DIR = tmp / 'packs'
    packs.LEDGER = pack_install.LEDGER = tmp / 'packs.json'
    pack_install.STAGING = tmp / 'packs-staging'
    packs.PACKS_DIR.mkdir()
    try:
        refresh_caches()
        catalog_size = len(mcp_catalog.load())

        # Inspect a valid pack wrapped in a folder, exactly like a GitHub zipball.
        report = pack_install.soi(pack_zip(wrapper='repo-abc123'), 'acme-thu.zip')
        check('a valid file can be inspected', report['ok'] and not report['error'])
        check("the zipball's outer folder is peeled off", report['id'] == 'acme.thu')
        check(
            'inspection names the connector to be added', report['connectors'] == ['acme-thu-con']
        )
        check('a pack without code is ranked data tier', report['tier'] == 'data')
        check(
            'inspection returns the sha256 to compare at install time', len(report['sha256']) == 64
        )
        check('INSPECTION places nothing in the store', store_is_empty())
        check('and the catalog is unchanged', len(mcp_catalog.load()) == catalog_size)

        # Windows' 260-character path limit: the staging folder is named by the
        # first 16 characters of the sha, not all 64, and a short or partial
        # staging_id is refused instead of matched by prefix.
        staged = staging_folder(report['sha256'])
        check(
            'staging uses a short 16-character folder name',
            staged.is_dir()
            and staged.name == report['sha256'][:16]
            and not (pack_install.STAGING / report['sha256']).exists(),
        )
        partial_id = pack_install.cai(report['sha256'][:16], report['sha256'][:16])
        check('a staging_id that is not the full sha is refused', not partial_id['ok'])

        wrong_sha = pack_install.cai(report['staging_id'], '0' * 64)
        check(
            'installing with the WRONG fingerprint is refused',
            not wrong_sha['ok'] and 'đã đổi' in wrong_sha['error'],
        )
        check('and still nothing is in the store', store_is_empty())

        installed = pack_install.cai(report['staging_id'], report['sha256'], enable=True)
        check('installing with the right fingerprint works', installed['ok'])
        refresh_caches()
        check("the pack's connector joins the catalog", len(mcp_catalog.load()) == catalog_size + 1)
        check('the install ledger records the pack', 'acme.thu' in pack_install.doc_so())
        ledger_row = pack_install.doc_so()['acme.thu']
        check(
            'the ledger records the installed fingerprint', ledger_row['sha256'] == report['sha256']
        )
        check('a pack without code has an empty code digest', ledger_row['code_digest'] == '')
        check('staging is cleared after install', not staging_folder(report['sha256']).exists())

        # Switching the pack off and on.
        pack_install.dat_bat_tat('acme.thu', False)
        refresh_caches()
        check(
            'switching the pack off takes its connector out of the catalog',
            len(mcp_catalog.load()) == catalog_size,
        )
        check(
            'but the pack stays listed so it can be switched back on',
            any(
                row['id'] == 'acme.thu' and row.get('enabled') is False for row in packs.installed()
            ),
        )
        pack_install.dat_bat_tat('acme.thu', True)
        refresh_caches()
        check(
            'switching it back on returns the connector',
            len(mcp_catalog.load()) == catalog_size + 1,
        )

        # Removal.
        removal_plan = pack_install.ke_hoach_go('acme.thu')
        check(
            'the removal plan names the connector', removal_plan['connectors'] == ['acme-thu-con']
        )
        check('and the connections affected', removal_plan['connections'] == [])
        removed = asyncio.run(pack_install.go('acme.thu'))
        refresh_caches()
        check(
            'after removal the catalog is back to how it was',
            removed['ok'] and len(mcp_catalog.load()) == catalog_size,
        )
        check('the pack folder is gone', not (packs.PACKS_DIR / 'acme.thu').exists())
        check('the install ledger drops the row', 'acme.thu' not in pack_install.doc_so())
        check('no junk folder is left in the store', no_trash_left())

        # Upgrading a pack over its own older version.
        first_version = pack_install.soi(pack_zip(), 'v1.zip')
        pack_install.cai(first_version['staging_id'], first_version['sha256'], enable=True)
        manifest_v2 = MANIFEST.format(pid='acme.thu').replace('version: 1.0.0', 'version: 2.0.0')
        second_version = pack_install.soi(pack_zip(manifest=manifest_v2), 'v2.zip')
        check(
            'upgrading your own pack is NOT reported as a duplicate connector',
            second_version['ok'] and second_version['connectors'] == ['acme-thu-con'],
        )
        check(
            'and inspection knows the older version is installed',
            (second_version.get('da_cai') or {}).get('version') == '1.0.0',
        )
        pack_install.cai(second_version['staging_id'], second_version['sha256'], enable=True)
        check(
            'after installing over it the ledger records the new version',
            pack_install.doc_so()['acme.thu']['version'] == '2.0.0',
        )
        check('no .trash folder is left', no_trash_left())
        asyncio.run(pack_install.go('acme.thu'))
        refresh_caches()

        # Hostile archives: (what is wrong, archive, words expected in the error).
        plain_manifest = MANIFEST.format(pid='x')
        hostile_archives = [
            (
                'leo ra ngoài bằng ..',
                raw_zip({'naota-pack.yaml': plain_manifest, '../../trom.txt': 'x'}),
                'leo ra ngoài',
            ),
            (
                'đường dẫn tuyệt đối',
                raw_zip({'naota-pack.yaml': plain_manifest, '/etc/passwd': 'x'}),
                'tuyệt đối',
            ),
            (
                'liên kết tượng trưng',
                raw_zip(
                    {'naota-pack.yaml': plain_manifest},
                    symlink=('plugin.py', '../../.secret_key'),
                ),
                'liên kết tượng trưng',
            ),
            (
                'mang theo tệp .env',
                raw_zip({'naota-pack.yaml': plain_manifest, '.env': 'SECRET=1'}),
                'không cho phép',
            ),
            (
                'mang theo khoá riêng',
                raw_zip({'naota-pack.yaml': plain_manifest, 'khoa.pem': 'x'}),
                'khoá riêng',
            ),
            ('không phải zip', b'khong phai zip', 'hợp lệ'),
        ]
        for problem, archive_bytes, expected_words in hostile_archives:
            refusal = pack_install.soi(archive_bytes, 'xau.zip')
            check(f'refused: {problem}', not refusal['ok'] and expected_words in refusal['error'])
            check(f'   and nothing written to the store: {problem}', store_is_empty())

        # Further refusals: (what is wrong, archive, file name, words in the error).
        # A bad id: via the ZIP path the folder is named after the manifest id, so
        # "id does not match the folder name" only happens with a hand-dropped
        # pack, which has its own test.
        more_refusals = [
            (
                'tỉ lệ nén bất thường',
                raw_zip({'naota-pack.yaml': plain_manifest}, bomb=True),
                'bom.zip',
                'tỉ lệ',
            ),
            (
                'quá nhiều tệp',
                raw_zip({f'f{number}.txt': 'x' for number in range(600)}),
                'nhieu.zip',
                'quá nhiều',
            ),
            (
                'trong gói không có naota-pack.yaml',
                raw_zip({'doc.txt': 'chao'}),
                'khong-manifest.zip',
                'naota-pack.yaml',
            ),
            (
                'id gói không hợp lệ',
                pack_zip(manifest='format: naota-pack\nspec: 1\nid: "Có Dấu"\n'),
                'id-xau.zip',
                'id gói',
            ),
            (
                'tệp không phải gói Naota',
                pack_zip(manifest='format: khong-phai\nspec: 1\nid: x\n'),
                'sai-format.zip',
                'format',
            ),
        ]
        for problem, archive_bytes, file_name, expected_words in more_refusals:
            refusal = pack_install.soi(archive_bytes, file_name)
            check(f'refused: {problem}', not refusal['ok'] and expected_words in refusal['error'])

        # A pack that ships Python code.
        code_pack = pack_zip(
            pid='acme.ma',
            cid='acme-ma-con',
            extra={
                'plugins/thu/plugin.py': 'def register(ctx):\n    pass\n',
                'plugins/thu/plugin.yaml': 'name: Thu\nenabled: false\n',
            },
        )
        code_report = pack_install.soi(code_pack, 'co-ma.zip')
        check(
            'a pack with .py files is ranked code tier',
            code_report['ok'] and code_report['tier'] == 'code',
        )
        check(
            'and inspection lists every code file for the confirmation screen',
            'plugins/thu/plugin.py' in code_report['py_files'],
        )
        pack_install.cai(code_report['staging_id'], code_report['sha256'])
        check(
            'for a pack with code the ledger records a digest of the code',
            len(pack_install.doc_so()['acme.ma']['code_digest']) == 64,
        )
        check(
            'installed without ticking enable, it stays OFF',
            pack_install.doc_so()['acme.ma']['enabled'] is False,
        )
        asyncio.run(pack_install.go('acme.ma'))

        # Inspected but never installed: staging is swept later.
        report = pack_install.soi(pack_zip(), 'bo-do.zip')
        check(
            'inspected but not installed stays in staging',
            staging_folder(report['sha256']).is_dir(),
        )
        check('expired staging is swept', pack_install.don_staging(ttl=0) >= 1)
        check('and that folder is gone', not staging_folder(report['sha256']).exists())
    finally:
        packs.PACKS_DIR, packs.LEDGER, pack_install.STAGING = original_paths
        pack_install.LEDGER = original_paths[1]
        refresh_caches()

import plugins_host  # noqa: E402

# Removing a plugin that ships with the app only marks it in STATE_DIR.
with tempfile.TemporaryDirectory() as work_dir:
    original_state_path = plugins_host._STATE_PATH
    plugins_host._STATE_PATH = Path(work_dir) / 'plugins.json'
    plugins_host._STATE_CACHE.update(sig=None, data=None)

    def plugins_by_slug():
        return {plugin['slug']: plugin for plugin in plugins_host.describe()}

    try:
        cards = plugins_by_slug()
        check(
            'every plugin card has a removed state',
            all('removed' in card for card in cards.values()),
        )
        SAMPLE = 'tool-audit'
        check('the sample plugin ships with the app', SAMPLE in cards)
        plugins_host.set_removed(SAMPLE, True)
        after_removal = plugins_by_slug()
        check('once removed it is marked removed', after_removal[SAMPLE]['removed'] is True)
        check(
            'and is NOT loaded any more (its tools vanish from every engine)',
            after_removal[SAMPLE]['loaded'] is False,
        )
        check(
            'the state is written in STATE_DIR, the code tree is not modified',
            plugins_host._STATE_PATH.is_file()
            and 'removed' in json.loads(plugins_host._STATE_PATH.read_text(encoding='utf-8')),
        )
        check(
            "the plugin's files are still in the install",
            (ROOT / 'system' / 'plugins' / SAMPLE / 'plugin.py').is_file(),
        )
        plugins_host.set_removed(SAMPLE, False)
        check('it can be reinstalled', plugins_by_slug()[SAMPLE]['removed'] is False)
    finally:
        plugins_host._STATE_PATH = original_state_path
        plugins_host._STATE_CACHE.update(sig=None, data=None)
        plugins_host.invalidate()

# Source-level guarantees in the installer.
installer_src = (SERVER / 'pack_install.py').read_text(encoding='utf-8')
check(
    "zip only, NO tar (tar's extractall still follows symlinks)",
    'tarfile' not in installer_src and 'import zipfile' in installer_src,
)
# Look for the CALL, not the word in a comment: the docstring mentions
# `TarFile.extractall` to explain why it is avoided, and that belongs there.
check('extraction is done by hand, never extractall', '.extractall(' not in installer_src)
check(
    'file modes are set by Naota, not taken from the archive',
    'os.chmod(out_path, 0o644)' in installer_src,
)
check('a fingerprint lock sits between viewing and installing', 'consent_sha256' in installer_src)

routes_src = (SERVER / 'routes' / 'packs.py').read_text(encoding='utf-8')
check(
    'the router never imports main',
    not any(
        line.strip().startswith(('import main', 'from main')) for line in routes_src.splitlines()
    ),
)
check(
    'every pack management endpoint requires a real sign-in',
    routes_src.count('if denied := _session_refusal(request):') >= 6
    and 'return None if _DEPS.co_phien(request) else _tu_choi()' in routes_src,
)
check(
    'uploads are read in chunks, not loaded whole into RAM before checking',
    'await file.read(1 << 20)' in routes_src,
)
check('SVG is NOT served', '.svg' not in routes_src)

packs_js = (DASHBOARD / 'packs.js').read_text(encoding='utf-8')
# The dashboard's Vietnamese text lives in the i18n dictionary; the UI only refers
# to keys. So every claim that "the screen must say X" checks BOTH halves:
# packs.js uses the right key, AND that key in vi.json holds the right sentence.
# Without the first half, deleting the line from the UI would stay green; without
# the second, rewording the key to mean the opposite would stay green.
vi_strings = json.loads((DASHBOARD / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
check('the confirmation screen is drawn from /packs/inspect', '/packs/inspect' in packs_js)
# A pack with code no longer asks the user to retype its id (the owner dropped
# that step). The red warning still shows, and the install button must not stay
# blocked by an input that no longer exists.
check(
    'a pack with code no longer has a retype-the-id box',
    'id="pkGo"' not in packs_js and 'store.inspect.type_wrong' not in packs_js,
)
install_click_at = packs_js.index("getElementById('pkCai').onclick")
check(
    'the Install button is no longer blocked by the retype box',
    'pkGo' not in packs_js[install_click_at : install_click_at + 400],
)
# The default of the "enable right after install" switch follows the pack's TIER:
# with code it is OFF, because the user should open the files before letting them
# run on their server; data only is ON. A data-only pack runs nothing, so leaving
# it idle after install is a trap (hit for real while testing migration: with a
# dead connection, installing the pack did nothing). The old check looked for
# "checked" near `id="pkBat"`. It stayed GREEN after the checkbox became an
# `aria-pressed` toggle, but only because there was nothing left to find: a dead
# canary nobody noticed. So pin the expression that actually decides it.
# The "you just scanned the Zalo QR, install the companion pack" entry has the
# switch on already (`tuy.batSan`), since the user has just connected that very
# service. Every other entry follows the tier. The runtime behaviour is in
# tests/js/test_cai_goi_di_kem.js.
check(
    'CANARY: a pack WITH CODE defaults to off (unless the entry point asks for on)',
    'const startOn = !runsCode || !!opts.batSan;' in packs_js
    and "switchButton('pkBat', startOn," in packs_js
    and "aria-pressed=\"${on ? 'true' : 'false'}\"" in packs_js,
)
code_title = vi_strings.get('store.inspect.code.title', '')
check(
    'it says plainly that the pack runs real code, no softening',
    'store.inspect.code.title' in packs_js
    and 'chạy Python thật' in code_title
    and 'máy chủ Naota' in code_title,
)

console_js = (DASHBOARD / 'console.js').read_text(encoding='utf-8')
check(
    'the Packs page is registered in the rail',
    '"packs"' in console_js and 'NaotaPacks' in console_js,
)
for lang in ('vi', 'en'):
    strings = json.loads((DASHBOARD / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    check(f'the {lang} dictionary has the Packs page label', bool(strings.get('page.packs.label')))

check(
    'the two empty plugin folders were cleaned up',
    not (ROOT / 'system' / 'plugins' / 'zalo-rule').exists()
    and not (ROOT / 'system' / 'plugins' / 'zalo-send').exists(),
)

for ignore_file in ('.gitignore', '.dockerignore'):
    ignore_text = (ROOT / ignore_file).read_text(encoding='utf-8')
    check(
        f'{ignore_file} ignores the pack ledger and staging',
        'server/packs.json' in ignore_text and 'server/packs-staging/' in ignore_text,
    )

if _failed_names:
    print(f'\nFAIL - test_cai_go_goi: {len(_failed_names)} lỗi: {_failed_names}')
    sys.exit(1)
print('\nOK - test_cai_go_goi: tất cả pass')
