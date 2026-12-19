"""The newest release is the HIGHER of VERSION and CHANGELOG.md on GitHub
(main._latest_remote_version).

    python tests/run.py phien_ban_moi_nhat

Why: raw.githubusercontent.com caches each file separately for five minutes. Right after a
release, the Updates page on a VPS showed a contradiction: the header (reading VERSION, still
old) said "already on the latest version" with no update button, while the list below
(reading CHANGELOG.md, already new) said a new version was out. Offline: httpx is faked.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-banmoi-'))

import httpx  # noqa: E402
import main  # noqa: E402

_failures = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


INSTALLED = '0.64.66'

# What the fake GitHub serves. CHANGELOG None means a 404.
github = {'VERSION': '0.64.66\n', 'CHANGELOG': None, 'version_unreachable': False}
changelog_downloads = {'count': 0}


def changelog_with(*versions):
    entries = ''.join(f'## [{v}] - 2026-09-27\n### Sửa lỗi\n- Sửa {v}.\n\n' for v in versions)
    return '# Nhật ký\n\n' + entries


class FakeResponse:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text


class FakeGithubClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, url, **kwargs):
        if url.endswith('/VERSION'):
            if github['version_unreachable']:
                raise httpx.ConnectError('mất mạng')
            return FakeResponse(200, github['VERSION'])
        if url.endswith('/CHANGELOG.md'):
            changelog_downloads['count'] += 1
            if github['CHANGELOG']:
                return FakeResponse(200, github['CHANGELOG'])
            return FakeResponse(404, '')
        return FakeResponse(404, '')


def fresh_version_info(**github_state):
    """Drop the changelog cache, apply `github_state`, and ask for version info."""
    main._CL_REMOTE.update({'at': 0.0, 'releases': [], 'err': None})
    changelog_downloads['count'] = 0
    github.update(github_state)
    return asyncio.run(main.version_info())


real_client = httpx.AsyncClient
real_read_version = main._read_version

try:
    httpx.AsyncClient = FakeGithubClient
    main._read_version = lambda: INSTALLED

    # 1. The reported case: VERSION still cached old, CHANGELOG already new.
    info = fresh_version_info(
        VERSION='0.64.66\n',
        CHANGELOG=changelog_with('0.64.67', '0.64.66'),
        version_unreachable=False,
    )
    expect(
        'VERSION cũ + CHANGELOG mới: có bản mới',
        info['update_available'] and info['latest'] == '0.64.67',
    )
    expect('không báo lỗi khi đã có số từ CHANGELOG', info['error'] is None)

    # 2. The mirror image: VERSION is new, CHANGELOG still the cached old copy.
    info = fresh_version_info(VERSION='0.64.67\n', CHANGELOG=changelog_with('0.64.66'))
    expect(
        'VERSION mới + CHANGELOG cũ: vẫn có bản mới',
        info['update_available'] and info['latest'] == '0.64.67',
    )

    # 3. Both sources equal the installed version: nothing new.
    info = fresh_version_info(VERSION='0.64.66\n', CHANGELOG=changelog_with('0.64.66', '0.64.65'))
    expect(
        'hai nguồn bằng bản đang cài: không báo bản mới',
        not info['update_available'] and info['latest'] == '0.64.66',
    )

    # 4. VERSION unreachable but CHANGELOG available: still finds the new release.
    info = fresh_version_info(version_unreachable=True, CHANGELOG=changelog_with('0.64.67'))
    expect(
        'VERSION lỗi mạng: lấy từ CHANGELOG, bỏ lỗi',
        info['latest'] == '0.64.67' and info['error'] is None,
    )
    github['version_unreachable'] = False

    # 5. Both broken: report the error and claim no update.
    info = fresh_version_info(version_unreachable=True, CHANGELOG=None)
    expect(
        'cả hai hỏng: không có bản mới, có lỗi',
        not info['update_available'] and info['latest'] is None and info['error'],
    )
    github['version_unreachable'] = False

    # 6. The changelog cache: reused for a minute, refetched once it is older than that.
    fresh_version_info(VERSION='0.64.66\n', CHANGELOG=changelog_with('0.64.66'))
    after_first = changelog_downloads['count']
    asyncio.run(main.version_info())
    expect(
        'bấm Kiểm tra lại liền tay: không tải lại CHANGELOG (cache còn mới)',
        changelog_downloads['count'] == after_first == 1,
    )
    main._CL_REMOTE['at'] -= 120  # age the cache past one minute
    github['CHANGELOG'] = changelog_with('0.64.67', '0.64.66')
    info = asyncio.run(main.version_info())
    expect(
        'cache cũ hơn 1 phút mà VERSION chưa thấy mới: tải lại CHANGELOG, ra bản mới',
        changelog_downloads['count'] == 2
        and info['latest'] == '0.64.67'
        and info['update_available'],
    )

    # 7. The update button must take its target version from the same single source.
    main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
    expect(
        'main.py không còn tự đọc VERSION ở chỗ khác ngoài _latest_remote_version',
        main_source.count('/main/VERSION') == 1,
    )
finally:
    httpx.AsyncClient = real_client
    main._read_version = real_read_version

if _failures:
    print('\nFAIL:', len(_failures), _failures)
    raise SystemExit(1)
print('\nOK - phien_ban_moi_nhat')
