"""The update log page must stay light and be served from a cache.

Why this exists: CHANGELOG.md grew to about 939 KB across 680 releases. The old
`changelog_index` re-read and re-parsed the local file on every call, downloaded the same
939 KB again from raw.githubusercontent.com, parsed that too, and answered with roughly
923 KB of JSON, with no caching anywhere. The Updates page called it twice in a row, so a
local machine spent about 2.2 seconds and 1.8 MB to draw 20 rows. On a VPS far from GitHub
that was slow enough for people to assume the page was broken, with no error shown.

What this file pins down:
  1. `/changelog` is paged (20 releases by default) and `total` counts the full list.
  2. A repeat call inside the TTL does not touch the network; only `refresh=1` forces it.
  3. When GitHub is unreachable the page is not blank: the installed release's log is served.

Run:
    python tests/run.py nhat_ky_cap_nhat_nhanh
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-changelog-test-')

import main  # noqa: E402

INSTALLED_VERSION = '0.5.0'

failures = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def build_changelog(newest, oldest=1):
    """Fake CHANGELOG text with releases 0.x.y numbered from `newest` down to `oldest`."""
    sections = [
        f'## [0.{n // 10}.{n % 10}] - 2026-09-01\n### Sửa lỗi\n- việc số {n}\n'
        for n in range(newest, oldest - 1, -1)
    ]
    return '\n'.join(sections)


# Fifty releases are installed; GitHub knows one more (0.5.1) that is not installed yet.
LOCAL_CHANGELOG = build_changelog(50)
REMOTE_CHANGELOG = build_changelog(51)
network_calls = {'count': 0}


class FakeResponse:
    status_code = 200
    text = REMOTE_CHANGELOG


class FakeClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, url):
        network_calls['count'] += 1
        return FakeResponse()


class BrokenClient(FakeClient):
    async def get(self, url):
        network_calls['count'] += 1
        raise OSError('mạng hỏng')


class FakeHttpx:
    AsyncClient = FakeClient


# No real network access at all: CI may run without internet.
sys.modules['httpx'] = FakeHttpx
main._read_version = lambda: INSTALLED_VERSION
main._CL_LOCAL.update({'sig': ('gia',), 'releases': main._parse_changelog(LOCAL_CHANGELOG)})
main._cl_local_releases = lambda: main._CL_LOCAL['releases']


def clear_caches():
    main._CL_REMOTE.update({'at': 0.0, 'releases': [], 'err': None})
    main._CL_MERGED.update({'key': None, 'data': None})
    network_calls['count'] = 0


def payload_bytes(data):
    return len(json.dumps(data, ensure_ascii=False).encode('utf-8'))


async def check_paging():
    first = await main.changelog_index(limit=20, offset=0)
    expect('trang đầu chỉ trả 20 bản, không trả cả kho', len(first['releases']) == 20)
    expect('total vẫn là số bản ĐẦY ĐỦ', first['total'] == 51)
    expect('bản mới nhất đứng đầu', first['releases'][0]['version'] == '0.5.1')
    expect('latest tính trên danh sách đầy đủ', first['latest'] == '0.5.1')
    expect('biết là có bản mới chưa cài', first['update_available'] is True)
    expect('đánh dấu bản chưa cài', first['releases'][0]['installed'] is False)
    expect(
        'đánh dấu bản đang chạy',
        any(release.get('is_current') for release in first['releases']),
    )

    second = await main.changelog_index(limit=20, offset=20)
    expect(
        'trang hai lấy đúng đoạn tiếp theo',
        len(second['releases']) == 20
        and second['releases'][0]['version'] != first['releases'][0]['version'],
    )
    expect('trang hai vẫn báo đúng total', second['total'] == 51)
    expect('trang hai nhớ offset đã hỏi', second['offset'] == 20)

    everything = await main.changelog_index(limit=0)
    expect('limit=0 vẫn lấy được tất cả', len(everything['releases']) == 51)


async def check_cache():
    expect('lần đầu có ra mạng đúng một lần', network_calls['count'] == 1)
    for _ in range(5):
        await main.changelog_index(limit=20)
    expect('gọi thêm 5 lần nữa KHÔNG ra mạng lần nào', network_calls['count'] == 1)

    await main.changelog_index(limit=20, refresh=True)
    expect('refresh=True mới ép tải lại', network_calls['count'] == 2)


async def check_payload_size():
    one_page = payload_bytes(await main.changelog_index(limit=20))
    full_list = payload_bytes(await main.changelog_index(limit=0))
    expect(
        f'một trang nhẹ hơn hẳn cả kho ({one_page} < {full_list})',
        one_page * 2 < full_list,
    )


async def run_online():
    clear_caches()
    await check_paging()
    await check_cache()
    await check_payload_size()


async def run_offline():
    """GitHub down: the page still lists the installed releases and reports the error."""
    clear_caches()
    FakeHttpx.AsyncClient = BrokenClient
    try:
        page = await main.changelog_index(limit=20)
        expect('mất mạng vẫn trả nhật ký của bản đang cài', len(page['releases']) == 20)
        expect('mất mạng thì nêu lỗi ra chứ không giấu', bool(page['error']))
        expect('mất mạng thì không bịa ra bản mới', page['update_available'] is False)
    finally:
        FakeHttpx.AsyncClient = FakeClient


asyncio.run(run_online())
asyncio.run(run_offline())

print()
if failures:
    print('ĐỎ: ' + ', '.join(failures))
else:
    print('OK - test_nhat_ky_cap_nhat_nhanh: tất cả pass')
sys.exit(1 if failures else 0)
