"""The health check on npx's install folder, run before a stdio session spawns `npx -y <package>`.

Run alone, offline:  python tests/run.py npx_cache_integrity
(a fake `npx` stands in for the real one)

Seen on a VPS: `npx -y mcp-server-gsc@latest` died with MODULE_NOT_FOUND at every start. Its
folder `~/.npm/_npx/fe1c444f68b53df6` contained `node_modules/ajv` and `node_modules/hono` with no
package.json inside, debris of an install killed midway. npx kept reusing the folder, so pressing
Check never helped. Now such a folder is moved aside before the spawn.

What this file holds in place:
- the folder name equals npm's own hash (values taken from a live npm 10.9.9 cache);
- the npx command line is either parsed or refused, never guessed at;
- broken trees are spotted and healthy ones are not;
- a folder is never moved while something may still be writing to it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-npx-cache-'))
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH / 'state')
os.environ['HOME'] = str(SCRATCH / 'home')
for subfolder in ('state', 'home'):
    (SCRATCH / subfolder).mkdir(parents=True, exist_ok=True)
for cache_variable in ('npm_config_cache', 'NPM_CONFIG_CACHE'):
    os.environ.pop(cache_variable, None)

import npx_cache  # noqa: E402

failures = []


def check(label, passed, detail=''):
    tail = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


def write(path, content=''):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content)
    path.write_text(text, encoding='utf-8')


def make_old(folder, seconds):
    """Backdate the folder and everything inside it, so it looks untouched for `seconds`."""
    stamp = time.time() - seconds
    for parent, subdirs, files in os.walk(folder):
        for name in subdirs + files:
            os.utime(os.path.join(parent, name), (stamp, stamp))
    os.utime(folder, (stamp, stamp))


def build_tree(folder, broken=False):
    """A miniature npx folder shaped like the real one: a root package.json, the connector package
    and its dependencies. `broken` leaves ajv without its package.json, the shape from the VPS."""
    modules = folder / 'node_modules'
    write(folder / 'package.json', {'dependencies': {'conn-pkg': '^1.0.0'}})
    write(
        modules / 'conn-pkg/package.json',
        {
            'name': 'conn-pkg',
            'dependencies': {'ajv-formats': '^3', 'ajv': '^8'},
            'optionalDependencies': {'fsevents': '^2'},
        },
    )
    write(
        modules / 'ajv-formats/package.json', {'name': 'ajv-formats', 'dependencies': {'ajv': '^8'}}
    )
    write(
        modules / '@scope/lib/package.json', {'name': '@scope/lib', 'dependencies': {'nested': '1'}}
    )
    write(modules / '@scope/lib/node_modules/nested/package.json', {'name': 'nested'})
    write(modules / 'ajv/dist/index.js', 'module.exports = {}')
    if not broken:
        write(modules / 'ajv/package.json', {'name': 'ajv'})


# Part 1: the folder name npx derives from the package list.
FAKE_ROOT = Path('/x/_npx')
KNOWN_HASHES = (
    ('mcp-server-gsc@latest', 'fe1c444f68b53df6'),
    ('@playwright/mcp@latest', '9833c18b2d85bc59'),
    ('hostinger-api-mcp@latest', 'a7204b5813574340'),
)
for package, expected in KNOWN_HASHES:
    check(
        f'hash: {package} -> {expected} (live npm 10.9.9 cache)',
        npx_cache.install_dir([package], FAKE_ROOT).name == expected,
    )
check(
    "hash: several packages are sorted like npm (node localeCompare 'en')",
    npx_cache.install_dir(['b-pkg', '@a/pkg', 'A-pkg'], FAKE_ROOT).name == '0518b90eb3b76f21',
)

# Part 2: reading the command line, or declining to guess.
specs = npx_cache.package_specs
check('parse: npx -y pkg@latest', specs('npx', ['-y', 'pkg@latest']) == (['pkg@latest'], None))
check(
    'parse: npx.cmd with a Windows-style path name',
    specs('npx.cmd', ['--yes', 'pkg']) == (['pkg'], None),
)
check(
    'parse: --package twice, the positional is the bin',
    specs('npx', ['-y', '-p', 'a', '--package=b', 'run-me']) == (['a', 'b'], None),
)
check(
    'parse: --cache is honoured',
    specs('npx', ['-y', '--cache', '/c', 'pkg']) == (['pkg'], '/c'),
)
check(
    'parse: --key=value options are skipped',
    specs('npx', ['-y', '--registry=https://r', 'pkg', '--port', '1']) == (['pkg'], None),
)
check(
    'parse: an unknown option that may take a value -> refuse',
    specs('npx', ['-y', '--registry', 'https://r', 'pkg']) is None,
)
check('parse: a local directory spec -> refuse', specs('npx', ['-y', './tool']) is None)
check('parse: --call -> refuse', specs('npx', ['-c', 'echo hi']) is None)
check(
    'parse: not npx -> None',
    specs('uvx', ['some-mcp']) is None and specs('node', ['x.js']) is None,
)

# Part 3: locating the npm cache.
home = SCRATCH / 'home'
home_env = {'HOME': str(home)}
check('cache root: ~/.npm/_npx by default', npx_cache.npx_root(home_env) == home / '.npm' / '_npx')
check(
    'cache root: npm_config_cache wins',
    npx_cache.npx_root(dict(home_env, npm_config_cache='/c')) == Path('/c/_npx'),
)
npmrc = home / '.npmrc'
write(npmrc, 'registry=https://r\ncache=/from-npmrc\n')
check('cache root: cache= in ~/.npmrc', npx_cache.npx_root(home_env) == Path('/from-npmrc/_npx'))
npmrc.unlink()

# Part 4: what counts as broken.
healthy = SCRATCH / 't-ok'
build_tree(healthy)
check(
    'healthy tree: no problem (optional dep absent is fine, nested resolution works)',
    npx_cache.inspect_tree(healthy) == [],
    npx_cache.inspect_tree(healthy),
)
damaged = SCRATCH / 't-bad'
build_tree(damaged, broken=True)
findings = npx_cache.inspect_tree(damaged)
check(
    'the failing shape: a package folder without package.json',
    'node_modules/ajv: no package.json' in findings,
    findings,
)
check(
    'and its dependents are reported too',
    any(line.startswith('node_modules/ajv-formats: dependency ajv') for line in findings),
    findings,
)
missing_dep = SCRATCH / 't-miss'
build_tree(missing_dep)
write(
    missing_dep / 'node_modules/conn-pkg/package.json',
    {'name': 'conn-pkg', 'dependencies': {'gone': '1'}},
)
check(
    'a declared dependency that is not there at all',
    npx_cache.inspect_tree(missing_dep) == ['node_modules/conn-pkg: dependency gone missing'],
    npx_cache.inspect_tree(missing_dep),
)
check(
    'nothing installed yet: no problem to report',
    npx_cache.inspect_tree(SCRATCH / 'nowhere') == [],
)

# Part 5: prepare() repairs a folder only when nobody can be writing to it.
npx_root = home / '.npm' / '_npx'


def folder_for(package):
    return npx_root / npx_cache.install_dir([package], npx_root).name


def prepare(package):
    return npx_cache.prepare('npx', ['-y', package], home_env)


fake_folder = folder_for('fake-mcp@latest')
outcome = prepare('fake-mcp@latest')
check(
    'absent folder: a cold start, nothing touched',
    outcome.get('state') == 'absent' and outcome.get('dir') == str(fake_folder),
    outcome,
)
build_tree(fake_folder)
make_old(fake_folder, 3600)
check(
    'healthy folder: ok, left alone',
    prepare('fake-mcp@latest').get('state') == 'ok' and fake_folder.is_dir(),
)
# Break it, with a fresh timestamp as if an install were writing right now.
(fake_folder / 'node_modules/ajv/package.json').unlink()
os.utime(fake_folder / 'node_modules/ajv', None)
outcome = prepare('fake-mcp@latest')
check(
    'broken but just written to: busy, not moved (another install may be running)',
    outcome.get('state') == 'busy' and fake_folder.is_dir(),
    outcome,
)
make_old(fake_folder, 3600)
npx_cache.claim(str(fake_folder))
outcome = prepare('fake-mcp@latest')
check(
    'broken but claimed by a starting session: busy, not moved',
    outcome.get('state') == 'busy' and fake_folder.is_dir(),
    outcome,
)
npx_cache.release(str(fake_folder))
outcome = prepare('fake-mcp@latest')
check(
    'broken and quiet: repaired, folder moved out of the way',
    outcome.get('state') == 'repaired' and not fake_folder.exists(),
    outcome,
)
leftovers = sorted(entry.name for entry in npx_root.iterdir())
check('nothing left beside it', leftovers == [], leftovers)
check('the next start is a cold start', prepare('fake-mcp@latest').get('state') == 'absent')
check(
    'not npx: skipped',
    npx_cache.prepare(sys.executable, ['x.py'], home_env).get('state') == 'skipped',
)


# Part 5b: a symlink loop inside node_modules must not trap the walk.
def package_paths(base):
    return sorted(
        path.relative_to(base).as_posix() for path in npx_cache._package_dirs(base / 'node_modules')
    )


if os.name != 'nt':
    looped = SCRATCH / 't-loop'
    build_tree(looped)
    modules = looped / 'node_modules'
    without_links = package_paths(looped)
    # conn-pkg/node_modules/cycle points back at conn-pkg; the scoped variant
    # @scope/lib/node_modules/@in/cyc points back at @scope/lib; self-link points at itself.
    (modules / 'conn-pkg/node_modules').mkdir(parents=True)
    os.symlink('..', modules / 'conn-pkg/node_modules/cycle')
    (modules / '@scope/lib/node_modules/@in').mkdir(parents=True)
    os.symlink('../..', modules / '@scope/lib/node_modules/@in/cyc')
    os.symlink('.', modules / 'self-link')
    started = time.time()
    with_links = package_paths(looped)
    check(
        'symlink cycle: the package walk skips symlinked entries and ends',
        with_links == without_links and time.time() - started < 5,
        with_links,
    )
    check(
        'symlink cycle: inspect_tree returns normally (healthy tree, no problem)',
        npx_cache.inspect_tree(looped) == [],
        npx_cache.inspect_tree(looped),
    )
    loop_folder = folder_for('loop-mcp@latest')
    build_tree(loop_folder)
    loop_modules = loop_folder / 'node_modules'
    (loop_modules / 'conn-pkg/node_modules').mkdir(parents=True)
    os.symlink('..', loop_modules / 'conn-pkg/node_modules/cycle')
    make_old(loop_folder, 3600)
    outcome = prepare('loop-mcp@latest')
    check(
        'symlink cycle: prepare returns normally on a healthy folder',
        outcome.get('state') == 'ok',
        outcome,
    )
    (loop_modules / 'ajv/package.json').unlink()
    make_old(loop_folder, 3600)
    outcome = prepare('loop-mcp@latest')
    check(
        'symlink cycle: prepare still repairs a broken folder',
        outcome.get('state') == 'repaired' and not loop_folder.exists(),
        outcome,
    )
else:
    print('skip symlink cycle check on Windows (symlinks need extra rights)')

# Part 6: a real session start clears the broken folder before npx is launched.
import mcp_client  # noqa: E402

bin_dir = SCRATCH / 'bin'
bin_dir.mkdir()
slow_server = Path(__file__).resolve().parent / '_slow_start_mcp_server.py'
marker_dir = SCRATCH / 'marker'
marker_dir.mkdir()
fake_npx = bin_dir / 'npx'
fake_npx.write_text(
    f'#!/bin/sh\nexec "{sys.executable}" "{slow_server}" --delay 0 --marker "{marker_dir}"\n'
)
fake_npx.chmod(fake_npx.stat().st_mode | stat.S_IEXEC)
build_tree(fake_folder, broken=True)
make_old(fake_folder, 3600)
if os.name != 'nt':
    # Give the absolute path: `_argv` looks in the venv bin before PATH, and a genuine npx there
    # would go online for "fake-mcp". The check matches on the file name, still "npx".
    connection = {
        'id': 'npx1',
        'transport': 'stdio',
        'command': str(fake_npx),
        'args': ['-y', 'fake-mcp@latest'],
        'env': {'HOME': str(home)},
        'label': 'fake npx source',
    }
    spec = mcp_client._conn_spec(connection)

    async def start_and_list():
        session = mcp_client.pool._get(spec)[1]
        try:
            listed = await session.list_tools()
        finally:
            # Close on the loop that owns the subprocess.
            await mcp_client.pool.close_all()
        return session, listed

    session, listed = asyncio.run(start_and_list())
    check(
        'session start moved the broken folder aside before spawning npx',
        session.npx_check.get('state') == 'repaired' and not fake_folder.exists(),
        session.npx_check,
    )
    check('and treated the start as cold (install budget)', session._cold_start is True)
    check(
        'the server behind npx then started normally',
        [tool['name'] for tool in listed] == ['echo'],
        listed,
    )
else:
    print('skip session check on Windows (needs a shell script on PATH)')

print()
if failures:
    print(f'RED {len(failures)}: ' + '; '.join(failures[:4]))
    raise SystemExit(1)
print('All green.')
