"""A pack can carry a TOOL, and the code inside it runs only after a person has seen it and agreed.

Run with `python tests/run.py goi_chay_ma`. Plain script: no pytest, no network, no real store.

This is the other half of the promise that "everything is a pack": before this, a pack could
only add connectors, meaning new DATA SOURCES but no new ABILITIES.

The decision was to allow Python code, because the owner looks at the pack before installing it.
So the `NAOTA_ENABLE_USER_PLUGINS` switch does NOT apply to packs. That is consistent, not a
loosening, and this test pins down exactly where the consistency lives:

- The env switch closes the hole "the folder is writable, so code runs with nobody clicking".
  That hole is REAL for `<brain>/plugins/`, since a model can write into the vault through
  `naota_write_file`.
- The installer removes that condition: a person clicks, a screen lists every `.py` file, and a
  signature of the code is recorded.
- So instead of the env switch a pack faces TWO other locks: it needs a row in the install ledger
  (proof it went through the installer), and the code signature recomputed from disk has to match
  the one stored at install time.

The second lock is checked at LOAD time, not just at install time, because whoever can write
`plugin.py` can also write `packs.json`: a lock that lives only in the installer guards only the
installer.
"""

from _paths import ROOT, SERVER, DASHBOARD  # noqa: E402,F401
import asyncio
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path

import pack_install
import packs
import plugins_host

PACK = 'acme.tool'
TOOL = 'goi_chao'
_failed = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failed.append(label)


MANIFEST_TEMPLATE = (
    'format: naota-pack\n'
    'spec: 1\n'
    'id: {pid}\n'
    'version: 1.0.0\n'
    'name: {{vi: "Gói thử"}}\n'
    'compat: {{app: "{compat}"}}\n'
    'provides:\n'
    '  plugins: [plugins/{slug}]\n'
)

# The plugin shipped inside the test pack: one greeting tool, plus an unload hook it registers.
PLUGIN_SOURCE = """UNLOADED = []

SCHEMA = {{"type": "object", "properties": {{"ten": {{"type": "string"}}}}}}


def _greet(args, ctx):
    who = args.get("ten") or "ban"
    return "xin chao " + str(who)


def register(ctx):
    ctx.register_tool(
        name="{tool}",
        description="Chao mot cai",
        handler=_greet,
        min_mode="readonly",
        schema=SCHEMA,
    )
    ctx.on_unload(lambda: UNLOADED.append(1))
"""

PLUGIN_MANIFEST = """name: Chao tu goi
version: 1.0.0
min_mode: readonly
enabled: true
tools: [{tool}]
"""


def pack_zip(pid=PACK, slug='chao', tool=TOOL, compat='>=0.1.0', extra=None):
    members = {
        'naota-pack.yaml': MANIFEST_TEMPLATE.format(pid=pid, slug=slug, compat=compat),
        f'plugins/{slug}/plugin.py': PLUGIN_SOURCE.format(tool=tool),
        f'plugins/{slug}/plugin.yaml': PLUGIN_MANIFEST.format(tool=tool),
    }
    members.update(extra or {})
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, 'w') as bundle:
        for member, body in members.items():
            bundle.writestr(member, body)
    return raw.getvalue()


def routed(tool):
    """Rebuild the plugin cache and say whether a full access engine would see `tool`."""
    plugins_host.invalidate()
    return tool in plugins_host.plugin_tools('full', None)[1]


def load_error(slug):
    return plugins_host._load_all(None)['errors'].get(slug, '')


def reset_caches():
    packs.invalidate()
    plugins_host.invalidate()
    plugins_host._STATE_CACHE.update(sig=None, data=None)


def install(zip_bytes, filename):
    report = pack_install.soi(zip_bytes, filename)
    pack_install.cai(report['staging_id'], report['sha256'], enable=True)
    return report


def scenario_tool_reaches_hub():
    report = pack_install.soi(pack_zip(), 'co-tool.zip')
    check(
        'inspection puts a pack with .py files in the code tier',
        report['ok'] and report['tier'] == 'code',
    )
    check(
        'and lists the plugins so the consent screen can show them',
        report.get('plugins') == ['chao'],
    )
    check('NO tool exists before install', not routed(TOOL))

    pack_install.cai(report['staging_id'], report['sha256'], enable=True)
    cards = {card['slug']: card for card in plugins_host.describe()}
    check(
        "the plugin card shows 'pack' as its source", cards.get('chao', {}).get('source') == 'pack'
    )
    check("and says LOADED, not 'on (not loaded)'", cards['chao']['loaded'] is True)
    check("the pack's tool reaches the hub", routed(TOOL))

    call = plugins_host.plugin_tools('full', None)[1][TOOL]['call']
    check('and really answers a call', asyncio.run(call({'ten': 'Vương'})) == 'xin chao Vương')


def scenario_code_changed_after_consent():
    # Bytes, not text: on Windows `write_text` turns \n into \r\n, so writing the same text back
    # produces a file with other bytes and the code signature no longer matches, by design. Good
    # to know in real use too: open a pack plugin in a Windows editor and save it, and the pack
    # reports "code changed" even though not one letter moved.
    plugin_file = packs.PACKS_DIR / PACK / 'plugins' / 'chao' / 'plugin.py'
    approved = plugin_file.read_bytes()
    plugin_file.write_bytes(approved + b'\n# them mot dong\n')
    check('changing the code makes the tool disappear', not routed(TOOL))
    reason = load_error('chao')
    check('and the reason says the code changed', 'đã đổi' in reason)
    check('the reason points to the fix (reinstall from the store)', 'Kho cài đặt' in reason)
    plugin_file.write_bytes(approved)
    check('restoring the exact bytes brings it back', routed(TOOL))


def scenario_dropped_in_by_hand():
    ledger = pack_install.doc_so()
    row = ledger.pop(PACK)
    pack_install._ghi_so(ledger)
    check('a pack with no ledger row does NOT run its code', not routed(TOOL))
    check(
        'and the reason says it never went through the installer', 'trình cài' in load_error('chao')
    )
    ledger[PACK] = row
    pack_install._ghi_so(ledger)
    check('with the row back it runs again', routed(TOOL))


def scenario_disable_and_uninstall():
    pack_install.dat_bat_tat(PACK, False)
    check('turning the pack off removes the tool from every engine', not routed(TOOL))
    pack_install.dat_bat_tat(PACK, True)
    check('turning it back on returns the tool', routed(TOOL))

    asyncio.run(pack_install.go(PACK))
    check('uninstalling removes the tool', not routed(TOOL))
    leftovers = [
        name for name in sys.modules if name.startswith('naota_plugin_') and 'chao' in name
    ]
    check('and leaves no stale module in memory', not leftovers)
    check('the pack folder is gone too', not (packs.PACKS_DIR / PACK).exists())


def scenario_bundled_name_is_protected():
    bundled = sorted(plugins_host._slug_bundled())
    check('the list of plugins shipped with the app is readable', len(bundled) >= 5)
    taken = bundled[0]
    report = pack_install.soi(pack_zip(pid='acme.cuop', slug=taken, tool='x_tool'), 'cuop-ten.zip')
    check(
        'a pack reusing a bundled plugin name is refused',
        not report['ok'] and taken in report['error'],
    )
    check('and nothing is written to the store', not any(packs.PACKS_DIR.iterdir()))


def scenario_startup_compat_scan():
    install(pack_zip(pid='acme.cu', slug='chao2', tool='tool_cu'), 'cu.zip')
    check('a pack matching the version is enabled as usual', routed('tool_cu'))
    manifest = packs.PACKS_DIR / 'acme.cu' / 'naota-pack.yaml'
    text = manifest.read_text(encoding='utf-8')
    text = text.replace('compat: {app: ">=0.1.0"}', 'compat: {app: ">=99.0.0"}')
    manifest.write_text(text, encoding='utf-8')
    packs.invalidate()
    switched_off = pack_install.quet_tuong_thich()
    check(
        'the startup scan TURNS OFF a pack that no longer matches the version',
        any(item['id'] == 'acme.cu' for item in switched_off),
    )
    first_reason = switched_off[0]['reason'] if switched_off else ''
    check('and gives a readable reason', 'cần Naota' in first_reason)
    check('its tool disappears', not routed('tool_cu'))
    check(
        'but the pack is NOT deleted (downgrade then upgrade and it runs again)',
        (packs.PACKS_DIR / 'acme.cu').is_dir(),
    )
    asyncio.run(pack_install.go('acme.cu'))


# Module paths the installer writes to, pointed at a scratch folder for the whole run.
SCRATCH_PATHS = (
    (packs, 'PACKS_DIR', 'packs'),
    (packs, 'LEDGER', 'packs.json'),
    (pack_install, 'LEDGER', 'packs.json'),
    (pack_install, 'STAGING', 'packs-staging'),
    (plugins_host, '_STATE_PATH', 'plugins.json'),
)

with tempfile.TemporaryDirectory() as scratch_dir:
    saved = [getattr(module, attr) for module, attr, _ in SCRATCH_PATHS]
    for module, attr, relative in SCRATCH_PATHS:
        setattr(module, attr, Path(scratch_dir) / relative)
    packs.PACKS_DIR.mkdir()
    try:
        reset_caches()
        scenario_tool_reaches_hub()
        scenario_code_changed_after_consent()
        scenario_dropped_in_by_hand()
        scenario_disable_and_uninstall()
        scenario_bundled_name_is_protected()
        scenario_startup_compat_scan()
    finally:
        for (module, attr, _), value in zip(SCRATCH_PATHS, saved):
            setattr(module, attr, value)
        reset_caches()

# Source canaries
host_source = (SERVER / 'plugins_host.py').read_text(encoding='utf-8')


def host_slice(marker, length):
    start = host_source.index(marker)
    return host_source[start : start + length]


# The env switch must stay EXACTLY as is for user and vault plugins: widening it reopens the very
# hole it exists to close.
admission = host_slice('def _admission', 4000)
check(
    'the env switch still covers vault and global plugins',
    "if source in ('user', 'vault') and not user_ok:" in admission
    and '_admission(source, pdir.name, pdir, user_ok)' in host_source,
)
check(
    'but NOT packs (they face consent plus a code signature instead)',
    "if source == 'pack':" in admission and '_pack_duoc_nap' in admission,
)

pack_loop = host_source.index('for slug, folder, _pack_id in _pack_plugin_dirs()')
check(
    'source order: bundled first, then pack, then user/vault',
    pack_loop > host_source.index('for folder in _plugin_folders(BUNDLED_DIR)')
    and pack_loop < host_source.index("for source, base in (('user', GLOBAL_DIR)"),
)

# Putting a plugin folder on sys.path would SHADOW the server's real modules for every import the
# plugin makes; a pack holding its own config.py would be enough.
import_entry = host_slice('def _import_entry', 1600)
check(
    'loading a module does NOT touch sys.path',
    'sys.path.insert' not in import_entry and 'submodule_search_locations' in import_entry,
)
check(
    'a failed load leaves nothing in sys.modules',
    'sys.modules.pop(module_name, None)' in import_entry,
)

check(
    'ctx.on_unload exists so a plugin can close its threads and sockets',
    'def on_unload(self' in host_source,
)
check(
    'unload runs callbacks in REVERSE registration order',
    'for callback in reversed(' in host_source,
)
check(
    'and pops the module from sys.modules',
    'sys.modules.pop(module_name, None)' in host_source[host_source.index('def unload') :],
)
check(
    'switching a plugin off really STOPS it, not just hides it',
    'if not enabled:' in host_source
    and host_source.index('if not enabled:')
    < host_source.index("if source == 'pack':\n        # A pack plugin is not switched alone"),
)

install_source = (SERVER / 'pack_install.py').read_text(encoding='utf-8')
uninstall_body = install_source.split('async def go(', 1)[1]
check(
    "uninstall stops the pack's plugins BEFORE deleting its folder",
    uninstall_body.index('plugins_host.unload(slug)')
    < uninstall_body.index('pack_dir = packs.PACKS_DIR / pid'),
)
check(
    'the installer refuses packs that take a bundled plugin name',
    '_slug_bundled()' in install_source,
)
check('a startup compatibility scan exists', 'def quet_tuong_thich' in install_source)
check(
    'main.py calls that scan at startup',
    'pack_install.quet_tuong_thich()' in (SERVER / 'main.py').read_text(encoding='utf-8'),
)

console_js = (DASHBOARD / 'console.js').read_text(encoding='utf-8')
# Dashboard text lives in the i18n dictionaries and console.js only uses keys. Check BOTH sides:
# the `pack` branch of the source table calls the right key, AND vi.json gives that key its label.
vi_labels = json.loads((DASHBOARD / 'i18n' / 'vi.json').read_text(encoding='utf-8'))
# Since 2026-11-20 the Plugins page is a single list; a store plugin gets a "Naota Store" tag
# instead of its own group heading.
tag_markup = (
    'return `<span class="pl-tag pack">${esc(tt("cs.pl_tag_pack"))}',
    'return `<span class="pl-tag pack">${esc(tt(\'cs.pl_tag_pack\'))}',
)
check(
    "a pack's plugin card carries the 'Naota Store' tag",
    any(markup in console_js for markup in tag_markup)
    and vi_labels.get('cs.pl_tag_pack', '') == 'Naota Store',
)
check(
    'pack plugins are managed only from the store page, never switched one by one',
    'class="pl-bypack" data-open=' in console_js and 'cs.pl_d_pack_note' in console_js,
)

if _failed:
    print(f'\nFAIL - test_goi_chay_ma: {len(_failed)} lỗi: {_failed}')
    sys.exit(1)
print('\nOK - test_goi_chay_ma: tất cả pass')
