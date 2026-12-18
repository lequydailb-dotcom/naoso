"""Node.js security floor: the version check, the News item, and three pins that must agree.

    python tests/run.py node_security      (offline)

The Node.js security release of 2026-10-21 (CVE-2026-111497, a Brotli RCE, plus 9 others)
was fixed in 22.23.4, 24.22.1 and 26.12.1. Naota runs Claude Code, Codex and npx MCP servers
on the machine's own Node.js, so that floor lives in three places: the Docker image pin,
install.sh and server/node_security.py. This file keeps them in step and checks that the
News item appears only on a machine that is still unpatched.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-node-sec-'))
import node_security  # noqa: E402

_failures = []


def check(label, passed, note=''):
    print(f'{"ok  " if passed else "FAIL"} {label}' + ('' if passed else f'  [{note}]'))
    if not passed:
        _failures.append(label)


ns = node_security
LONG_DASH = re.compile('[' + chr(0x2013) + chr(0x2014) + ']')  # en and em dash

# ---- Parsing and classification ---------------------------------------------------------
check('parse_version reads `node --version` output', ns.parse_version('v22.12.0\n') == (22, 12, 0))
check('parse_version rejects garbage', ns.parse_version('command not found') is None)

# `node --version` output -> expected verdict. Odd majors and old even ones are end of life.
EXPECTED_CLASS = {
    'v18.20.4': 'eol',
    'v20.18.0': 'eol',
    'v22.12.0': 'outdated',
    'v22.23.3': 'outdated',
    'v22.23.4': 'ok',
    'v22.30.0': 'ok',
    'v23.11.0': 'eol',
    'v24.22.0': 'outdated',
    'v24.22.1': 'ok',
    'v25.9.0': 'eol',
    'v26.12.0': 'outdated',
    'v26.12.1': 'ok',
    'v27.0.0': 'ok',
}
for version_text, expected in EXPECTED_CLASS.items():
    verdict = ns.classify(ns.parse_version(version_text))
    check(f'classify {version_text} = {expected}', verdict == expected, verdict)
check('no Node.js at all is not flagged', ns.classify(None) == 'ok')

# ---- The News item ----------------------------------------------------------------------
check('patched machine gets no notice', ns.notice((22, 23, 4), 'native') is None)
check('machine without Node.js gets no notice', ns.notice(None, 'native') is None)

windows_item = ns.notice((22, 12, 0), 'windows')
windows_fields = windows_item or {}
check(
    'unpatched machine gets a high-priority security notice',
    bool(windows_item)
    and windows_item['kind'] == 'security'
    and windows_item['priority'] == 'high',
    windows_item,
)
check(
    'notice names the installed version',
    'v22.12.0' in windows_fields.get('summary', ''),
    windows_item,
)
check(
    'notice id is scoped under the advisory id',
    str(windows_fields.get('id', '')).startswith(ns.ADVISORY_ID + ':'),
    windows_item,
)
check(
    'notice links the official advisory',
    windows_fields.get('cta', {}).get('url') == ns.ADVISORY_URL,
)
check('Windows notice says how to upgrade with winget', 'winget' in windows_fields.get('body', ''))

docker_item = ns.notice((20, 18, 0), 'docker')
check(
    'Docker notice says to update Naota, not Node.js by hand',
    'update.sh' in (docker_item or {}).get('body', ''),
    docker_item,
)
for mode in ('docker', 'windows', 'native'):
    for version in ((22, 1, 0), (20, 1, 0)):
        rendered = json.dumps(ns.notice(version, mode), ensure_ascii=False)
        check(f'no long dashes in {mode} notice for {version}', not LONG_DASH.search(rendered))

# ---- The three pins agree ---------------------------------------------------------------
dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
from_line = re.search(r'^FROM node:(\d+)\.(\d+)\.(\d+)-', dockerfile, re.M)
docker_pin = tuple(int(part) for part in from_line.groups()) if from_line else None
check(
    'Dockerfile pins an exact Node.js release (a floating tag can come from a stale cache)',
    bool(docker_pin),
    from_line,
)
check(
    'Dockerfile Node.js pin is patched',
    bool(docker_pin) and ns.classify(docker_pin) == 'ok',
    docker_pin,
)

install_script = (ROOT / 'install.sh').read_text(encoding='utf-8')
install_floors = dict(re.findall(r'(\d+)\) echo (\d+\.\d+\.\d+);;', install_script))
module_floors = {str(major): '.'.join(map(str, floor)) for major, floor in ns.PATCHED.items()}
check(
    'install.sh node_floor matches node_security.PATCHED',
    install_floors == module_floors,
    (install_floors, module_floors),
)

# The broadcast file must still parse. NAOTA 1.0.0 has no older installs to broadcast to, so
# there is no per-id assertion here; the feed check below covers the machine-specific item.
json.loads((ROOT / 'ANNOUNCEMENTS.json').read_text(encoding='utf-8'))

# ---- The feed swaps the broadcast for this machine's own result -------------------------
import main  # noqa: E402


async def news_feed_for(node_version):
    """Build the notifications feed as if this machine ran `node_version`."""

    async def empty_changelog(*args, **kwargs):
        return {'releases': [], 'latest': '0', 'current': '0'}

    async def broadcast_from_file():
        source = (ROOT / 'ANNOUNCEMENTS.json').read_text(encoding='utf-8')
        return main._parse_announcements(source), None

    saved = (main.changelog_index, main._load_community_announcements, ns.node_version)
    main.changelog_index = empty_changelog
    main._load_community_announcements = broadcast_from_file
    ns.node_version = lambda: node_version
    main._NOTIFICATION_CACHE.update({'at': 0.0, 'data': None})
    try:
        return await main._notifications_data()
    finally:
        main.changelog_index, main._load_community_announcements, ns.node_version = saved
        main._NOTIFICATION_CACHE.update({'at': 0.0, 'data': None})


def node_items(feed):
    return [item for item in feed['items'] if str(item.get('id', '')).startswith(ns.ADVISORY_ID)]


patched_items = node_items(asyncio.run(news_feed_for((22, 23, 4))))
check(
    'patched machine: broadcast dropped, no Node.js item in News',
    patched_items == [],
    patched_items,
)
unpatched_items = node_items(asyncio.run(news_feed_for((22, 12, 0))))
check(
    'unpatched machine: exactly one Node.js item, the machine-specific one',
    len(unpatched_items) == 1 and 'v22.12.0' in unpatched_items[0]['summary'],
    unpatched_items,
)
security_entry = json.dumps({'announcements': [{'id': 'x', 'title': 't', 'kind': 'security'}]})
check(
    'parser keeps the security kind',
    main._parse_announcements(security_entry)[0]['kind'] == 'security',
)

print()
if _failures:
    print(f'{len(_failures)} test FAILED: ' + ', '.join(_failures))
    sys.exit(1)
print('All node_security tests passed.')
