"""The VERSION file must match the newest entry in CHANGELOG.md.

    python tests/run.py version_khop

Real incident: three releases in a row were written into the changelog while `VERSION` stayed
behind. The Update page reads two separate sources (the top panel compares `VERSION` on main,
the badge below reads `CHANGELOG.md`), so one screen showed two contradicting lines:
"you are on the latest (vX)" next to "new version available: vY".

It was worse than it looked. `update_available` is computed from `VERSION`, so it came out
FALSE: Docker users got neither the button nor the Redeploy hint. Three patches sat there
that nobody could install, with no error anywhere, and the old suite stayed green all three
times.

Nothing breaks at runtime, only the release path, so a dev machine never shows it. That makes
it a job for a test rather than for someone's memory.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import re
import sys

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


SEMVER = re.compile(r'^(\d+)\.(\d+)\.(\d+)$')
CHANGELOG_HEADING = re.compile(r'^## \[(.+?)\](?:\s*-\s*(\S+))?', re.M)


def as_tuple(version):
    """Numeric sort key; anything malformed sorts as 0.0.0."""
    match = SEMVER.match(version)
    return tuple(int(part) for part in match.groups()) if match else (0, 0, 0)


version_file = ROOT / 'VERSION'
changelog_file = ROOT / 'CHANGELOG.md'

check('có file VERSION', version_file.is_file())
check('có file CHANGELOG.md', changelog_file.is_file())

current_version = version_file.read_text(encoding='utf-8').strip()
entries = CHANGELOG_HEADING.findall(changelog_file.read_text(encoding='utf-8'))
entry_versions = [version for version, _date in entries]

check(
    "VERSION đúng dạng x.y.z (không có 'v', không xuống dòng thừa)",
    bool(SEMVER.match(current_version)),
)
check('CHANGELOG có ít nhất một mục phiên bản', len(entries) >= 1)

# The main check. One release out of step and the Update page contradicts itself while
# Docker users lose every way to upgrade.
newest_entry = entry_versions[0] if entries else ''
check(
    f'CANARY: VERSION ({current_version}) khớp mục mới nhất trong CHANGELOG ({newest_entry})',
    current_version == newest_entry,
)

# A malformed heading would be parsed as garbage by the Update page and silently treated as
# 0.0.0, so every heading has to be a clean x.y.z.
malformed = [version for version in entry_versions if not SEMVER.match(version)]
check(f'mọi mục trong nhật ký đều đúng dạng x.y.z (sai: {malformed})', not malformed)

# The Update page takes the first heading as the newest and never re-sorts, so the file
# itself has to be newest-first, with no release listed twice.
ordered = [as_tuple(version) for version in entry_versions if SEMVER.match(version)]
check('nhật ký xếp mới nhất trên cùng', ordered == sorted(ordered, reverse=True))
check('không có phiên bản trùng trong nhật ký', len(ordered) == len(set(ordered)))

# Finally the endpoint must read that very file, not a constant copied somewhere by hand.
import main  # noqa: E402

check('máy chủ báo đúng phiên bản trong file VERSION', main._read_version() == current_version)

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_version_khop_changelog: tất cả pass')
