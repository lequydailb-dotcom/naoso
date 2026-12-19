"""The "Install from .zip" button on the Plugins page.

Run with: python tests/run.py plugin_zip   (plain script, offline, own NAOTA_STATE_DIR)

A zip is inspected first and only the exact sha256 that was inspected may be installed; the result
always starts switched off. Covered here:

1. Archive safety is shared with store packs (same extractor), so path traversal, symlinks,
   compression bombs and oversized files are turned away here as well.
2. Plugin shape: plugin.yaml and plugin.py at the top or inside a single folder, a valid slug that
   collides with no bundled or store-pack plugin, and no compiled code.
3. Installing writes STATE_DIR/plugins/<slug>/ with `enabled: false` whatever the zip says,
   nothing loads before the owner switches it on, and overwriting needs `replace`.
4. A zip that is a whole store pack is answered with `kind: pack` and goes to the pack inspector.
5. Both routes refuse callers without a real session.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import hashlib
import io
import os
import stat
import sys
import tempfile
import zipfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-plugin-zip-')
for gate in ('NAOTA_ENABLE_USER_PLUGINS', 'NAOTA_ENABLE_VAULT_PLUGINS'):
    os.environ.pop(gate, None)

import fastyaml  # noqa: E402
import pack_install  # noqa: E402
import plugin_install  # noqa: E402
import plugins_host  # noqa: E402

failures = []


def check(label, passed, detail=''):
    tail = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


MANIFEST = (
    'name: Zip demo\nslug: {slug}\nversion: 1.2.0\ndescription: Echo tool for tests.\n'
    'author: Test\nenabled: {enabled}\nmin_mode: readonly\ntools: [{tool}]\nhooks: []\n'
)
CODE = (
    'def register(ctx):\n'
    "    ctx.register_tool(name='{tool}', description='echo', min_mode='safe',\n"
    "                      handler=lambda args, ctx: 'hi')\n"
)
DEMO = 'zip-demo'


def plugin_zip(
    slug=DEMO,
    tool='zip_demo_echo',
    enabled='true',
    folder='',
    extra=None,
    manifest=None,
    code=None,
    leave_out=(),
):
    """Build a deflated plugin zip in memory; `extra` names starting with / or .. stay unprefixed."""
    prefix = folder + '/' if folder else ''
    if manifest is None:
        manifest = MANIFEST.format(slug=slug, enabled=enabled, tool=tool)
    if code is None:
        code = CODE.format(tool=tool)
    entries = []
    if 'plugin.yaml' not in leave_out:
        entries.append((prefix + 'plugin.yaml', manifest))
    if 'plugin.py' not in leave_out:
        entries.append((prefix + 'plugin.py', code))
    for name, body in (extra or {}).items():
        escapes = name.startswith(('/', '..'))
        entries.append((name if escapes else prefix + name, body))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, body in entries:
            archive.writestr(name, body)
    return buffer.getvalue()


def symlink_zip():
    link = zipfile.ZipInfo('data.txt')
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('plugin.yaml', MANIFEST.format(slug='lnk', enabled='false', tool='t'))
        archive.writestr('plugin.py', CODE.format(tool='t'))
        archive.writestr(link, '/etc/passwd')
    return buffer.getvalue()


def store_pack_zip():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(
            'naota-pack.yaml',
            'format: naota-pack\nspec: 1\nid: acme.pz\nversion: 1.0.0\nname: {en: Pz}\n',
        )
        archive.writestr('plugins/pz/plugin.yaml', 'name: pz\n')
        archive.writestr('plugins/pz/plugin.py', 'def register(ctx):\n    pass\n')
    return buffer.getvalue()


def loaded_tools():
    plugins_host.invalidate()
    tools, _ = plugins_host.plugin_tools('full', None)
    return {tool['fn'] for tool in tools}


def listing(slug):
    return next((entry for entry in plugins_host.describe(None) if entry['slug'] == slug), None)


def installed_manifest_text():
    return (plugins_host.GLOBAL_DIR / DEMO / 'plugin.yaml').read_text(encoding='utf-8')


def refused(label, data, needle=''):
    report = plugin_install.inspect(data, 'x.zip')
    error = (report.get('error') or '').lower()
    check(label, not report.get('ok') and needle.lower() in error, report)
    return report


def first_install():
    """A bare plugin at the zip root whose manifest asks to be enabled."""
    seen = plugin_install.inspect(plugin_zip(enabled='true'), 'zip-demo.zip')
    check('inspect: bare plugin ok', seen.get('ok') and seen.get('kind') == 'plugin', seen)
    check('inspect: slug from manifest', seen.get('slug') == DEMO)
    check(
        'inspect: version + name',
        seen.get('version') == '1.2.0' and seen.get('name') == 'Zip demo',
    )
    check(
        'inspect: tool min_mode read from register_tool',
        seen.get('tools') == [{'name': 'zip_demo_echo', 'min_mode': 'safe'}],
        seen.get('tools'),
    )
    listed = sorted(entry['path'] for entry in seen.get('files') or [])
    check('inspect: file list', listed == ['plugin.py', 'plugin.yaml'])
    check('inspect: says the zip asked for enabled', seen.get('enabled_in_zip') is True)
    target = plugins_host.GLOBAL_DIR / DEMO
    check('inspect: nothing in the plugins folder yet', not target.exists())
    check(
        'inspect: staging outside the plugins folder',
        plugins_host.GLOBAL_DIR not in plugin_install.STAGING.parents,
    )

    digest = seen['sha256']
    staged = pack_install.staging_dir(plugin_install.STAGING, digest)
    check(
        'inspect: short staging folder (Windows 260-char path limit)',
        staged.is_dir()
        and staged.name == digest[:16]
        and not (plugin_install.STAGING / digest).exists(),
    )
    truncated = plugin_install.install(digest[:16], digest[:16])
    check('install: a staging_id that is not a full sha256 is refused', not truncated.get('ok'))
    wrong_hash = plugin_install.install(seen['staging_id'], '0' * 64)
    check('install: sha256 mismatch refused', not wrong_hash.get('ok'))
    check('install: still nothing installed', not target.exists())

    done = plugin_install.install(seen['staging_id'], digest)
    check('install: ok', done.get('ok') and done.get('enabled') is False, done)
    check(
        'install: lands in STATE_DIR/plugins/<slug>',
        (target / 'plugin.py').is_file() and (target / 'plugin.yaml').is_file(),
    )
    stored = fastyaml.safe_load(installed_manifest_text())
    check(
        'install: forced enabled: false although the zip said true',
        stored.get('enabled') is False,
        stored,
    )
    check(
        'install: staging cleaned',
        not pack_install.staging_dir(plugin_install.STAGING, digest).exists(),
    )
    file_mode = stat.S_IMODE((target / 'plugin.py').stat().st_mode)
    check('install: archive modes ignored (0644)', file_mode == 0o644, oct(file_mode))

    entry = listing(DEMO)
    check(
        'listed as a user plugin, off, not loaded',
        entry is not None
        and entry['source'] == 'user'
        and not entry['enabled']
        and not entry['loaded'],
        entry,
    )
    check('tool absent while off', 'zip_demo_echo' not in loaded_tools())
    plugins_host.set_enabled(DEMO, True)
    check('tool loads only after switching on', 'zip_demo_echo' in loaded_tools())
    plugins_host.set_enabled(DEMO, False)


def replacing_existing():
    newer = MANIFEST.format(slug=DEMO, enabled='false', tool='zip_demo_echo')
    seen = plugin_install.inspect(plugin_zip(manifest=newer.replace('1.2.0', '1.3.0')))
    check(
        'inspect: reports the installed version',
        (seen.get('existing') or {}).get('version') == '1.2.0',
        seen.get('existing'),
    )
    refusal = plugin_install.install(seen['staging_id'], seen['sha256'])
    check(
        'replace refused without confirmation',
        not refusal.get('ok') and refusal.get('code') == 'exists',
        refusal,
    )
    check('old version untouched', '1.2.0' in installed_manifest_text())
    swapped = plugin_install.install(seen['staging_id'], seen['sha256'], replace=True)
    check(
        'replace with confirmation',
        swapped.get('ok') and swapped.get('replaced') is True,
        swapped,
    )
    check('new version in place', '1.3.0' in installed_manifest_text())
    leftovers = [
        path
        for path in plugins_host.GLOBAL_DIR.parent.iterdir()
        if path.name.startswith('.plugin-trash-')
    ]
    check('no trash left behind', not leftovers)


def folder_and_tool_discovery():
    # Without a slug in the manifest, the name of the wrapping folder is used.
    unnamed = 'name: Wrapped\nversion: 0.1.0\nenabled: false\n'
    wrapped = plugin_zip(folder='wrapped-one', manifest=unnamed, tool='wrapped_tool')
    seen = plugin_install.inspect(wrapped)
    check(
        'wrapped zip: slug from the folder',
        seen.get('ok') and seen.get('slug') == 'wrapped-one',
        seen,
    )
    check(
        'wrapped zip: tool and its min_mode found in the code',
        seen.get('tools') == [{'name': 'wrapped_tool', 'min_mode': 'safe'}],
        seen.get('tools'),
    )
    mixed = plugin_install.declared_tools(
        {'min_mode': 'full', 'tools': ['a', {'name': 'b', 'min_mode': 'safe'}, 3]},
        {'p.py': "ctx.register_tool('c', 'd', h)\nnot python ((("},
    )
    check(
        'declared_tools: manifest min_mode fallback, dict entries, code-only tools, bad source ignored',
        mixed == [{'name': 'a', 'min_mode': 'full'}, {'name': 'b', 'min_mode': 'safe'}],
        mixed,
    )
    positional_source = (
        "def register(ctx):\n    ctx.register_tool('c', 'd', h, None, None, 'full')\n"
    )
    positional = plugin_install.declared_tools({}, {'p.py': positional_source})
    check(
        'declared_tools: positional name and min_mode',
        positional == [{'name': 'c', 'min_mode': 'full'}],
        positional,
    )


def refusals():
    refused('traversal refused', plugin_zip(extra={'../evil.py': 'x'}))
    refused('absolute path refused', plugin_zip(extra={'/etc/evil': 'x'}))
    refused('symlink refused', symlink_zip())
    refused('compression bomb refused', plugin_zip(extra={'big.txt': '0' * (3 * 1024 * 1024)}))
    size_cap = pack_install.MAX_ZIP
    pack_install.MAX_ZIP = 1024
    refused('oversize zip refused', plugin_zip(extra={'pad.bin': os.urandom(4096)}))
    pack_install.MAX_ZIP = size_cap
    refused('missing plugin.py refused', plugin_zip(leave_out=('plugin.py',)), 'plugin.py')
    refused('missing plugin.yaml refused', plugin_zip(leave_out=('plugin.yaml',)), 'plugin.yaml')
    refused('bad slug refused', plugin_zip(slug='Bad Slug!'), 'slug')
    bundled_slug = sorted(plugins_host._slug_bundled())[0]
    clash = refused('bundled slug collision refused', plugin_zip(slug=bundled_slug))
    check('bundled collision code', clash.get('code') == 'bundled')
    refused(
        'compiled code refused',
        plugin_zip(extra={'__pycache__/helper.cpython-312.pyc': b'\x00' * 16}),
    )
    refused('native module refused', plugin_zip(extra={'fast.so': b'\x7fELF'}))
    refused('sensitive file refused', plugin_zip(extra={'.env': 'SECRET=1'}))
    refused('not a zip refused', b'this is not a zip')
    padding = 'a' * (pack_install.MAX_MANIFEST + 10)
    refused(
        'huge manifest refused',
        plugin_zip(manifest='name: x\nslug: big-mf\n# ' + padding + '\n'),
        'plugin.yaml',
    )
    # A slug already owned by an installed store pack.
    owner_pack = {'acme.demo': {'version': '1', 'enabled': True, 'plugins': ['pack-owned']}}
    pack_install._ghi_so(owner_pack)
    owned = refused('store-pack plugin slug refused', plugin_zip(slug='pack-owned'))
    check('pack collision code', owned.get('code') == 'pack')
    pack_install._ghi_so({})


def store_pack_is_handed_over(pack_bytes):
    seen = plugin_install.inspect(pack_bytes, 'pack.zip')
    check('pack zip reported as kind=pack', seen == {'ok': True, 'kind': 'pack'}, seen)
    digest = hashlib.sha256(pack_bytes).hexdigest()
    check(
        'pack zip leaves no plugin staging',
        not pack_install.staging_dir(plugin_install.STAGING, digest).exists(),
    )


def user_plugins_switched_off():
    os.environ['NAOTA_ENABLE_USER_PLUGINS'] = 'false'
    seen = plugin_install.inspect(plugin_zip(slug='gated-one'))
    check(
        'inspect reports user plugins globally off',
        seen.get('ok') and seen.get('user_gate') is False,
        seen,
    )
    done = plugin_install.install(seen['staging_id'], seen['sha256'])
    check('install still ok, says gated', done.get('ok') and done.get('user_gate') is False, done)
    os.environ.pop('NAOTA_ENABLE_USER_PLUGINS', None)


def routes(pack_bytes):
    try:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import routes.plugin_zip as plugin_zip_routes

        refreshed_brains = []
        app = FastAPI()
        plugin_zip_routes.register(
            app,
            plugin_zip_routes.PluginZipDeps(
                co_phien=lambda req: req.cookies.get('naota_session') == 'good',
                brain_root=lambda b: '',
                after_install=refreshed_brains.append,
            ),
        )
        client = TestClient(app)
        payload = plugin_zip(slug='route-demo', tool='route_demo_tool')

        def upload(archive_bytes, name='p.zip', **extra):
            files = {'file': (name, archive_bytes, 'application/zip')}
            return client.post('/plugins/inspect', files=files, **extra)

        def install(seen, **fields):
            body = {'staging_id': seen['staging_id'], 'consent_sha256': seen['sha256']}
            return client.post('/plugins/install', json={**body, **fields})

        check('route: inspect needs a session', upload(payload).status_code == 401)
        anonymous_install = install({'staging_id': 'x', 'sha256': 'x'})
        check('route: install needs a session', anonymous_install.status_code == 401)

        client.cookies.set('naota_session', 'good')
        seen = upload(payload, data={'brain': 'brain'}).json()
        check('route: inspect ok', seen.get('ok') and seen.get('slug') == 'route-demo', seen)
        installed = install(seen, replace='yes', brain='brain')
        check(
            'route: install ok and refresh called',
            installed.status_code == 200 and refreshed_brains == ['brain'],
            installed.text,
        )
        string_replace = install(upload(payload).json(), replace='yes')
        check(
            'route: replace needs replace === true, not a truthy string',
            string_replace.status_code == 400,
        )
        pack_install.STAGING = plugin_install.STAGING.parent / 'packs-staging'
        pack_answer = upload(pack_bytes, name='pack.zip').json()
        check(
            'route: pack zip answered by the pack inspector',
            pack_answer.get('kind') == 'pack' and pack_answer.get('id') == 'acme.pz',
            pack_answer,
        )
    except ImportError as missing:
        check(f'fastapi test client available ({missing})', False)


first_install()
replacing_existing()
folder_and_tool_discovery()
refusals()
PACK_ZIP = store_pack_zip()
store_pack_is_handed_over(PACK_ZIP)
user_plugins_switched_off()
routes(PACK_ZIP)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('all ok')
