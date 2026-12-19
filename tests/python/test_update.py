"""The update layer: update_state (pure helpers), the /update endpoints, and updater --dry-run.

Run:  python tests/run.py update    (no network).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-update-test-')

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


import update_state  # noqa: E402


def state():
    return update_state.read_state()


def forget_state():
    update_state.STATE_FILE.unlink(missing_ok=True)


# Version comparison.
expect('ver_newer 0.9.79 > 0.9.78', update_state.ver_newer('0.9.79', '0.9.78') is True)
expect('ver_newer bằng nhau - False', update_state.ver_newer('1.0.0', '1.0.0') is False)
expect('ver_newer local ahead - False', update_state.ver_newer('0.9.78', '0.9.79') is False)
expect('ver_tuple rác - coi như (0,0,0), không crash', update_state.ver_tuple('abc') == (0, 0, 0))

# Writing and reading the state file.
update_state.write_state({'phase': 'installing', 'old_version': '0.9.78'})
saved = state()
expect('write/read state giữ phase', saved.get('phase') == 'installing')
expect('write/read state giữ old_version', saved.get('old_version') == '0.9.78')
update_state.write_state({'phase': 'done'})
expect('write_state merge (không mất field cũ)', state().get('old_version') == '0.9.78')

# record_boot_version keeps the last good and the previous version.
forget_state()
update_state.record_boot_version('0.9.78')
expect('boot lần đầu: last_good = current', state().get('last_good_version') == '0.9.78')
expect('boot lần đầu: chưa có previous', state().get('previous_version') is None)
update_state.record_boot_version('0.9.79')
expect('boot lên bản mới: last_good cập nhật', state().get('last_good_version') == '0.9.79')
expect('boot lên bản mới: previous = bản cũ', state().get('previous_version') == '0.9.78')

# update_outcome(healthy, running, old, target).
outcome = update_state.update_outcome
expect('health đỏ - need_rollback', outcome(False, '0.9.79', '0.9.78', '0.9.79') == 'need_rollback')
expect(
    'health xanh + đúng target - success', outcome(True, '0.9.79', '0.9.78', '0.9.79') == 'success'
)
expect(
    'health xanh + version tiến (target rỗng) - success',
    outcome(True, '0.9.79', '0.9.78', None) == 'success',
)
expect(
    'health xanh nhưng version chưa đổi - version_mismatch',
    outcome(True, '0.9.78', '0.9.78', '0.9.79') == 'version_mismatch',
)

# More of the update_state contract.
expect('ver_tuple số hợp lệ -> tuple 3 phần', update_state.ver_tuple('1.2.3') == (1, 2, 3))
expect('ver_tuple bỏ tiền tố v', update_state.ver_tuple('v2.0.0') == (2, 0, 0))
# Healthy and past the old version but short of the target (main moved on during the pull) still
# counts as success: a healthy install is never rolled back just for not being the newest.
expect(
    'outcome: khoẻ + tiến qua old dù chưa tới target -> success',
    outcome(True, '0.9.79', '0.9.78', '0.9.80') == 'success',
)
forget_state()
for _boot in range(2):
    update_state.record_boot_version('1.0.0')
expect('boot lại cùng phiên bản -> không đặt previous', state().get('previous_version') is None)
update_state.STATE_FILE.write_text('{khong-phai-json', encoding='utf-8')
expect('read_state gặp JSON hỏng -> trả {}', state() == {})
forget_state()

# main.py on top of update_state, and /version reporting previous_version.
import asyncio  # noqa: E402
import main  # noqa: E402

# Keep the suite offline: fetching VERSION/CHANGELOG from GitHub is best effort, so every request
# answers 404 and version_info / do_update see latest=None.
import httpx  # noqa: E402


class NotFoundResponse:
    def __init__(self, status_code=404, text=''):
        self.status_code = status_code
        self.text = text


class OfflineClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, *args, **kwargs):
        return NotFoundResponse(404, '')


httpx.AsyncClient = OfflineClient

expect('main alias _ver_newer chạy', main._ver_newer('0.9.79', '0.9.78') is True)
forget_state()
update_state.write_state({'previous_version': '0.9.77'})
version_reply = asyncio.run(main.version_info())
expect('/version có khoá previous_version', 'previous_version' in version_reply)
expect('/version previous_version đúng giá trị', version_reply.get('previous_version') == '0.9.77')

# The boot hook must call the right pair of functions; a rename or signature change would make
# it fail silently.
forget_state()
boot_state = main._record_boot_version(main._read_version())
expect(
    'hook boot: _record_boot_version(_read_version()) chạy + đặt last_good = bản hiện tại',
    boot_state.get('last_good_version') == main._read_version(),
)

# GET /update/status.
update_state.write_state({'phase': 'health_check', 'result': None})
(update_state.STATE_DIR / 'update.log').write_text('dong 1\ndong 2\ndong 3\n', encoding='utf-8')
status_reply = main.update_status()  # a plain def, so it runs in the thread pool
expect('/update/status trả state.phase', status_reply['state'].get('phase') == 'health_check')
expect('/update/status trả log_tail', 'dong 3' in status_reply['log_tail'])

# POST /update refuses to run twice at once.
from fastapi.responses import JSONResponse  # noqa: E402
import datetime  # noqa: E402


def now_iso():
    return datetime.datetime.now().isoformat(timespec='seconds')


def is_json_status(reply, code):
    return isinstance(reply, JSONResponse) and reply.status_code == code


def json_body(reply):
    return json.loads(reply.body) if isinstance(reply, JSONResponse) else {}


def run_update():
    return asyncio.run(main.do_update())


update_state.write_state({'phase': 'pulling', 'started_at': now_iso()})
expect('update đang chạy (started_at gần đây) → 409', is_json_status(run_update(), 409))
update_state.write_state({'phase': 'idle'})  # clean up so nothing stays stuck
expect('có hàm _git_head', callable(getattr(main, '_git_head', None)))
expect('có hàm _update_recent', callable(getattr(main, '_update_recent', None)))
expect(
    '_update_recent: started_at rất cũ → False', main._update_recent('2000-01-01T00:00:00') is False
)
expect('_update_recent: started_at bây giờ → True', main._update_recent(now_iso()) is True)
expect('_update_recent: rỗng → False', main._update_recent('') is False)


async def watchtower_down():
    return False


async def watchtower_up():
    return True


class Patched:
    """Swap attributes of main for the length of a with-block, then put the originals back."""

    def __init__(self, **replacements):
        self.replacements = replacements
        self.originals = {}

    def __enter__(self):
        for name, value in self.replacements.items():
            self.originals[name] = getattr(main, name)
            setattr(main, name, value)
        return self

    def __exit__(self, *exc_info):
        for name, value in self.originals.items():
            setattr(main, name, value)
        return False


# A phase that looks busy but started long ago (docker restarting forever, a dead updater) must
# not stay stuck on 409. With docker mode and no Watchtower the request gets past the guard and
# ends in 400 instead, without spawning the updater.
with Patched(_deploy_mode=lambda: 'docker', _watchtower_reachable=watchtower_down):
    update_state.write_state({'phase': 'restarting', 'started_at': '2000-01-01T00:00:00'})
    expect(
        'phase cũ kẹt (started_at rất cũ) → KHÔNG 409, cho chạy lại (docker→400)',
        is_json_status(run_update(), 400),
    )
update_state.write_state({'phase': 'idle'})

# Claim then release: docker without Watchtower answers 400 and puts the phase back to idle, so
# nothing is left stuck at "preparing".
with Patched(_deploy_mode=lambda: 'docker', _watchtower_reachable=watchtower_down):
    update_state.write_state({'phase': 'idle'})
    expect('docker no-watchtower → 400', is_json_status(run_update(), 400))
    expect(
        'early-return nhả claim → phase idle (không kẹt preparing)', state().get('phase') == 'idle'
    )

# Docker, with a newer version on main whose image is not published yet. The bug: pressing Update
# right after a merge made Watchtower pull a `latest` that was still the old image, change nothing,
# and leave the button on "already updating, wait" for 15 minutes.
image_published = {'value': False}
image_queries = []
watchtower_runs = []


async def newer_on_main(cur=''):
    return '0.65.27', None


async def image_lookup(version):
    image_queries.append(version)
    return image_published['value']


async def watchtower_run(token, started_at):
    watchtower_runs.append(started_at)


previous_image_source = os.environ.get('NAOTA_IMAGE_SOURCE')
# The official image, which the release workflow stamps into the container.
os.environ['NAOTA_IMAGE_SOURCE'] = 'ghcr.io/vuongtex/naota'
docker_with_watchtower = Patched(
    _deploy_mode=lambda: 'docker',
    _watchtower_reachable=watchtower_up,
    _latest_remote_version=newer_on_main,
    _read_version=lambda: '0.65.26',
    _docker_image_published=image_lookup,
    _watchtower_update=watchtower_run,
)
try:
    with docker_with_watchtower:
        update_state.write_state({'phase': 'idle'})
        reply = run_update()
        body = json_body(reply)
        expect(
            'image chưa lên → báo chờ đóng gói, không gọi Watchtower',
            is_json_status(reply, 409)
            and body.get('retry') is True
            and 'đang đóng gói' in body.get('error', '')
            and image_queries == ['0.65.27'],
        )
        expect('image chưa lên → nhả claim, bấm lại được ngay', state().get('phase') == 'idle')
        image_published['value'] = True
        reply = run_update()
        expect(
            'image đã lên → gọi Watchtower, phase restarting',
            isinstance(reply, dict)
            and reply.get('ok') is True
            and state().get('phase') == 'restarting',
        )
        image_published['value'] = None
        update_state.write_state({'phase': 'idle'})
        reply = run_update()
        expect(
            'không hỏi được GHCR → không chặn oan, vẫn gọi Watchtower',
            isinstance(reply, dict) and reply.get('ok') is True,
        )
        # A user's VPS stuck on an old version: an image built on a PC and loaded onto the VPS
        # lives in no registry, so pulling can never update it.
        os.environ['NAOTA_IMAGE_SOURCE'] = ''
        watchtower_runs.clear()
        update_state.write_state({'phase': 'idle'})
        reply = run_update()
        body = json_body(reply)
        expect(
            'self-built image → says pulling cannot update it, names the official image, never calls Watchtower',
            is_json_status(reply, 400)
            and body.get('self_built') is True
            and 'ghcr.io/vuongtex/naota:latest' in body.get('error', '')
            and watchtower_runs == []
            and body.get('manual') == 'docker compose up -d --pull always',
        )
        expect('self-built image → releases the claim', state().get('phase') == 'idle')
finally:
    if previous_image_source is None:
        os.environ.pop('NAOTA_IMAGE_SOURCE', None)
    else:
        os.environ['NAOTA_IMAGE_SOURCE'] = previous_image_source


def repo_file(*parts):
    with open(os.path.join(str(ROOT), *parts), encoding='utf-8') as handle:
        return handle.read()


dockerfile = repo_file('Dockerfile')
publish_workflow = repo_file('.github', 'workflows', 'docker-publish.yml')
expect(
    'the release workflow stamps the official image, the Dockerfile carries it into the container',
    'NAOTA_IMAGE_SOURCE=${{ env.IMAGE }}' in publish_workflow
    and 'ARG NAOTA_IMAGE_SOURCE=""' in dockerfile
    and 'ENV NAOTA_IMAGE_SOURCE=${NAOTA_IMAGE_SOURCE}' in dockerfile
    and dockerfile.index('ARG NAOTA_IMAGE_SOURCE') > dockerfile.index('ENV NAOTA_CODEX_SANDBOX'),
)

# Watchtower answered while the container is still alive, so nothing was replaced: let go of
# "restarting" at once.
no_update_reason = main._watchtower_no_update_reason


def summary(**counts):
    return {'summary': counts}


expect(
    'Watchtower: không có image mới → nói rõ',
    'chưa thấy image mới' in no_update_reason(200, summary(scanned=1, updated=0, failed=0)),
)
expect(
    'Watchtower: thay hỏng → nói lỗi',
    'bị lỗi' in no_update_reason(200, summary(scanned=1, updated=0, failed=1)),
)
expect(
    'Watchtower: báo đã thay → im (container mới sắp lên)',
    no_update_reason(200, summary(updated=1, failed=0)) == '',
)
expect(
    'Watchtower bản cũ trả thân rỗng → coi như không thay',
    'chưa thấy image mới' in no_update_reason(200, None),
)
expect('Watchtower bận → 429', 'bận' in no_update_reason(429, None))
expect('Watchtower lỗi HTTP → nói mã', 'HTTP 503' in no_update_reason(503, None))

attempt_started = now_iso()


async def watchtower_replaced_nothing(token):
    return 200, summary(scanned=1, updated=0, failed=0)


async def connection_cut(token):
    raise ConnectionError('container đang bị thay')


def restarting_since(started_at):
    update_state.write_state(
        {'phase': 'restarting', 'started_at': started_at, 'result': None, 'error': None}
    )


def watchtower_pass():
    asyncio.run(main._watchtower_update('tok', attempt_started))


real_watchtower_post = main._watchtower_post
main._watchtower_post = watchtower_replaced_nothing
try:
    restarting_since(attempt_started)
    watchtower_pass()
    after = state()
    expect(
        'không thay gì → phase idle + result error kèm lý do (trang hiện lý do, nút bấm lại được)',
        after.get('phase') == 'idle'
        and after.get('result') == 'error'
        and 'chưa thấy image mới' in (after.get('error') or ''),
    )
    expect(
        'không thay gì → guard 409 không còn chặn (phase không thuộc nhóm đang chạy)',
        after.get('phase') not in main._UPDATE_ACTIVE,
    )
    restarting_since('2026-10-02T01:02:03')
    watchtower_pass()
    expect(
        'lần cập nhật khác đã bắt đầu → không đè trạng thái của nó',
        state().get('phase') == 'restarting',
    )

    main._watchtower_post = connection_cut
    restarting_since(attempt_started)
    watchtower_pass()
    expect('mất kết nối (đang bị thay) → giữ restarting', state().get('phase') == 'restarting')
finally:
    main._watchtower_post = real_watchtower_post
    update_state.write_state({'phase': 'idle', 'result': None, 'error': None})

# updater.py --dry-run plans without running git or pip.
import subprocess  # noqa: E402

updater_path = os.path.join(str(SERVER), 'updater.py')
dry_run = subprocess.run(
    [sys.executable, updater_path, '--dry-run', '--port', '7777', '--server-pid', '123'],
    capture_output=True,
    text=True,
    env={**os.environ},
)
expect('updater --dry-run (kèm --server-pid) thoát 0', dry_run.returncode == 0)
expect('updater --dry-run in PLAN', 'PLAN:' in (dry_run.stdout or ''))

# The four restart modes. Real bugs: a Mac without systemd was refused outright, and later a Mac
# WITH launchd had its PID killed and restarted by nohup, so launchd respawned a copy that fought
# for port 7777.
import updater  # noqa: E402

expect('service_mode: Windows -> windows', updater.service_mode('nt') == 'windows')
expect(
    'service_mode: Linux có systemd -> systemd',
    updater.service_mode('posix', systemd=True, launchd=False) == 'systemd',
)
expect(
    'service_mode: Mac/không launchd, không systemd -> nohup (KHÔNG bail lỗi)',
    updater.service_mode('posix', systemd=False, launchd=False) == 'nohup',
)
expect(
    'service_mode: Mac có launchd job -> launchd (ưu tiên trước cả systemd)',
    updater.service_mode('posix', systemd=True, launchd=True) == 'launchd',
)
with open(updater_path, encoding='utf-8') as handle:
    updater_source = handle.read()
expect(
    "updater không còn nhánh chặn 'Không có systemd service'",
    'Không có systemd service' not in updater_source,
)
expect(
    'chế độ launchd đổi ca bằng kickstart -k, KHÔNG kill PID + nohup (hết đua bind cổng)',
    'kickstart' in updater_source and "mode == 'launchd'" in updater_source,
)
expect(
    'has_launchd_job không bao giờ bật ngoài Mac (Linux CI không được gọi launchctl)',
    sys.platform == 'darwin' or updater.has_launchd_job() is False,
)

# /version names the platform so the page shows the right label (a Mac once read "Linux (systemd)").
platform_reply = asyncio.run(main.version_info())
expect('/version có khoá platform', platform_reply.get('platform') in ('windows', 'mac', 'linux'))
console_js = (main.DASHBOARD_PATH / 'console.js').read_text(encoding='utf-8')
expect("console.js hết hardcode nhãn 'Linux (systemd)'", 'Linux (systemd)' not in console_js)
expect('console.js có nhãn macOS theo platform', 'macOS' in console_js)
expect('main.py truyền --server-pid cho updater', '--server-pid' in repo_file('server', 'main.py'))

# The static cache key is computed by the SERVER, never typed by hand. Real bug: console.js?v=72
# stayed put for dozens of releases, browsers kept the OLD cached copy and every frontend fix was
# invisible.
#
# The key moved from <app version> to <crc32 fingerprint of each file>. Keying on the version
# changed all 42 URLs on every VERSION bump, emptied the immutable cache and made browsers fetch
# the full 1.6 MB again, which is exactly the "app is slow after an update" report. The invariant
# is unchanged (no file carries a dead key); it only got stronger, since the key now follows the
# file CONTENT instead of the version number.
import re  # noqa: E402

ASSET_KEY = r'/static/(\S+?\.(?:js|css))\?v=([\w.]+)'


def page_html():
    return asyncio.run(main.root()).body.decode('utf-8')


html = page_html()
main._app_version()
keys_before = dict(re.findall(ASSET_KEY, html))
expect(
    'mọi file .js/.css đều được gắn khoá cache, không sót cái nào',
    len(keys_before) > 30 and all(keys_before.values()),
)
# Compare the WHOLE key, not a substring: a valid crc32 may start with "72" (branch A4 had
# style.css?v=72de33ed).
expect(
    'KHÔNG còn khoá cache gõ tay ?v=72 (đã thay bằng khoá server tính)',
    not re.search(r'\?v=72(?![\w.])', html),
)
fingerprints = main._asset_fps(html)
console_fp = fingerprints.get('console.js')
expect(
    'khoá là VÂN TAY nội dung của chính file đó',
    keys_before.get('console.js') == console_fp and console_fp is not None,
)
# This is what the change trades for: editing ONE file busts the cache of that file only.
console_path = main.DASHBOARD_PATH / 'console.js'
original_console = console_path.read_bytes()
try:
    # A line of CODE, not a comment: the key hashes the minified copy and comments are dropped
    # by minification, so a comment-only edit deliberately keeps the key.
    console_path.write_bytes(original_console + b'\n;window.__canary = 1;\n')
    keys_after = dict(re.findall(ASSET_KEY, page_html()))
    expect(
        'sửa console.js thì RIÊNG nó đổi khoá',
        keys_after.get('console.js') != keys_before.get('console.js'),
    )
    # The startup scripts also ship as one bundle (static_bundle.py) whose key follows any file
    # inside it. The bundle is one gzip download, and every file keeps its own key for the
    # fallback and for lazily loaded pages.
    drifted = [
        name
        for name, key in keys_before.items()
        if name != 'console.js' and not name.startswith('_bundle/') and keys_after.get(name) != key
    ]
    expect('và mọi file khác GIỮ NGUYÊN khoá (cache vẫn ăn qua bản cập nhật)', not drifted)
finally:
    console_path.write_bytes(original_console)

# The notification inbox: community items and releases in one list.
announcements = [
    {
        'id': 'tin-hop-le',
        'kind': 'marketing',
        'title': 'Tin hợp lệ',
        'summary': 'Nội dung',
        'published_at': '2099-01-01',
        'priority': 'high',
        'cta': {'label': 'Xem', 'url': 'https://vuong.ai'},
    },
    {'id': 'tin-het-han', 'kind': 'community', 'title': 'Tin hết hạn', 'expires_at': '2000-01-01'},
    {
        'id': 'tin-url-xau',
        'kind': 'marketing',
        'title': 'Không chạy javascript URL',
        'cta': {'label': 'Xấu', 'url': 'javascript:alert(1)'},
    },
]
parsed = main._parse_announcements(json.dumps({'announcements': announcements}, ensure_ascii=False))
parsed_ids = [item['id'] for item in parsed]
expect('announcement hợp lệ được parse', 'tin-hop-le' in parsed_ids)
expect('announcement hết hạn bị lọc', 'tin-het-han' not in parsed_ids)
unsafe_link = next((item for item in parsed if item['id'] == 'tin-url-xau'), {})
expect('announcement chặn javascript URL', not (unsafe_link.get('cta') or {}).get('url'))

main._NOTIFICATION_CACHE.update({'at': 0.0, 'data': None})
inbox = asyncio.run(main.notifications_info())
expect('/notifications hợp nhất dữ liệu', inbox.get('unified') is True)
expect(
    '/notifications có release tự động',
    any(
        item.get('kind') == 'update' and item.get('id', '').startswith('release:')
        for item in inbox.get('items', [])
    ),
)


def dashboard_file(name):
    return (main.DASHBOARD_PATH / name).read_text(encoding='utf-8')


index_html = dashboard_file('index.html')
notifications_js = dashboard_file('notifications.js')
# bell-panel.js draws the bell's list (one list with a filter).
bell_panel_js = dashboard_file('bell-panel.js')
mobile_chat_js = dashboard_file('mobile-chat.js')
expect(
    'navbar có nút chuông và panel thông báo',
    'id="notificationTrigger"' in index_html and 'id="notificationPanel"' in index_html,
)
expect('frontend ghi nhớ đã đọc', 'naota.notifications.read' in notifications_js)
expect(
    'hộp thư mỗi lần 20 tin và có tải thêm',
    'PAGE_SIZE = 20' in bell_panel_js and 'notificationLoadMore' in bell_panel_js,
)
expect(
    'tin tức chỉ hiện tóm tắt, không render toàn bộ body trong thẻ',
    "var sub = news ? it.summary || ''" in bell_panel_js and 'it.body' not in bell_panel_js,
)
expect(
    'nút chuông được dời lên header mobile',
    'bellHome' in mobile_chat_js and 'bellToHeader()' in mobile_chat_js,
)

print()
if failed_labels:
    print(f'{len(failed_labels)} FAIL: {failed_labels}')
    sys.exit(1)
print('TẤT CẢ PASS')
