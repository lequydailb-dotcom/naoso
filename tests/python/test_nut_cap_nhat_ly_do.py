"""Why this machine has no "Update now" button: the app has to say it, not stay
quiet.

Run: python tests/python/test_nut_cap_nhat_ly_do.py

/version does try to ask GitHub for the latest release; when that fails the error
is swallowed into the `error` field, so this test also runs offline, only a few
seconds slower.

The complaint: some VPS installs had no update button and the owner could not
tell why.

The finding: NOTHING was broken. Watchtower, the piece that receives the button's
command, sat under `profiles: ["update"]` in docker-compose.yml, so a habitual
`docker compose up -d` never started it. Machines that once ran with
`--profile update` had the button, the rest did not. Working as designed.

But the app folded two very different reasons into ONE vague sentence ("update
with Redeploy"), leaving the owner no way to find out what their machine lacked:

  - watchtower_off: a token exists but the container cannot be reached.
  - no_token:      there is no token at all.

Folding them together throws away the one piece of information the owner needs.
So this file guards not "can it self-update" but "does it STATE THE RIGHT reason".

UPDATE: some new Hostinger installs did not auto-update because Watchtower was
missing. Stating the reason is needed but not enough: the right default matters
more than a good explanation. Watchtower now SHIPS in both compose files, so part
4 below guards the OPPOSITE of what the earlier version did. That is intended, not
a weakened test."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import io
import os
import re
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-nutcapnhat-')

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def read_repo_file(*parts):
    return io.open(os.path.join(ROOT, *parts), encoding='utf-8').read()


import main  # noqa: E402

# ---- 1. The reason code tells the two cases apart ----
expect('có hàm trả mã lý do', callable(getattr(main, '_watchtower_ly_do', None)))

saved_token = os.environ.get('WATCHTOWER_TOKEN')

# No token: the Hostinger stack, which deliberately came without Watchtower.
os.environ.pop('WATCHTOWER_TOKEN', None)
expect(
    'CANARY: không có token -> no_token (Hostinger, không bật được)',
    asyncio.run(main._watchtower_ly_do()) == 'no_token',
)

# Token present, container unreachable: a VPS started with `docker compose up -d` and no
# `--profile update`. The test has no "watchtower" host, so the connection fails, which is
# exactly that situation.
os.environ['WATCHTOWER_TOKEN'] = 'naota-update'
expect(
    'CANARY: có token mà không nối được -> watchtower_off (bật được bằng 1 lệnh)',
    asyncio.run(main._watchtower_ly_do()) == 'watchtower_off',
)

# The older bool helper must keep working: /update uses it and test_update.py patches it.
expect('hàm bool cũ còn dùng được', asyncio.run(main._watchtower_reachable()) is False)

if saved_token is None:
    os.environ.pop('WATCHTOWER_TOKEN', None)
else:
    os.environ['WATCHTOWER_TOKEN'] = saved_token

# ---- 2. /version must CARRY the reason code to the UI ----
# Without this field the frontend has nothing to tell the cases apart, and part 1 is wasted.
real_deploy_mode = main._deploy_mode
real_reason = main._watchtower_ly_do


async def reason_watchtower_off():
    return 'watchtower_off'


async def reason_none():
    return ''


async def must_not_probe():
    raise AssertionError('native/windows KHÔNG được dò watchtower')


def version_with(deploy_mode, reason_probe):
    main._deploy_mode = lambda: deploy_mode
    main._watchtower_ly_do = reason_probe
    return asyncio.run(main.version_info())


info = version_with('docker', reason_watchtower_off)
expect('/version có trường self_update_off', 'self_update_off' in info)
expect(
    'CANARY: docker không watchtower -> báo đúng mã',
    info.get('self_update_off') == 'watchtower_off',
)
expect('docker không watchtower -> can_self_update False', info.get('can_self_update') is False)

info = version_with('docker', reason_none)
expect('docker CÓ watchtower -> tự cập nhật được', info.get('can_self_update') is True)
expect('tự cập nhật được thì không kèm lý do', info.get('self_update_off') == '')

# native/windows always self-update and must NOT probe for Watchtower (a 4 second timeout for
# something irrelevant: a Windows machine has no compose network at all).
info = version_with('native', must_not_probe)
expect('native luôn tự cập nhật được', info.get('can_self_update') is True)
expect('CANARY: native KHÔNG đi dò watchtower', info.get('self_update_off') == '')

main._deploy_mode = real_deploy_mode
main._watchtower_ly_do = real_reason

# ---- 3. The dashboard has to give the COMMAND to run, not just "Watchtower is missing" ----
# Knowing what is missing without knowing what to type still leaves people stuck. That
# command is the whole value of the fix.
console_js = read_repo_file('dashboard', 'console.js')
expect('dashboard đọc mã lý do từ server', 'self_update_off' in console_js)
expect(
    'CANARY: nhánh watchtower_off chỉ ra ĐÚNG lệnh bật',
    'docker compose --profile update up -d' in console_js,
)
expect(
    'nhánh no_token nói Hostinger dùng Redeploy',
    re.search(r'no_token[\s\S]{0,600}Redeploy', console_js) is not None,
)
# People typed the right command and still got "no configuration file provided: not
# found": wrong folder, since its name depends on how the repo was cloned. "Run it in the
# folder holding the compose file" is correct but useless when they do NOT KNOW where that
# is. Docker knows, so the app asks Docker.
expect(
    "CANARY: có cách TÌM thư mục compose, không chỉ bảo 'đúng thư mục'",
    'com.docker.compose.project.working_dir' in console_js,
)
expect(
    'gọi tên đúng câu báo lỗi để người dùng nhận ra mình',
    'no configuration file provided' in console_js,
)
# An older server sends no reason code (new app, server not yet updated): nothing breaks,
# the old sentence stays.
expect(
    'thiếu mã lý do vẫn có câu dự phòng',
    re.search(r'docker compose up -d --pull always', console_js) is not None,
)

# ---- 4. Premise: Watchtower SHIPS by default, a fresh install can update right away ----
# This reverses the earlier design, whose cost was some new Hostinger installs never
# auto-updating for lack of Watchtower. Back then Watchtower hid behind
# `profiles: ["update"]` in the VPS compose (plain `docker compose up -d` never started it)
# and was absent from the Hostinger compose, so the update button showed on only a few
# machines, and a button like that is as good as none.
#
# The compose files are checked directly because every hint in the app rests on this
# premise: the day someone puts Watchtower back behind a profile, the dashboard text turns
# wrong and nobody notices.
vps_compose = read_repo_file('docker-compose.yml')
expect(
    'CANARY: watchtower KHÔNG còn nấp sau profile (up -d là phải có nút)',
    re.search(r'watchtower:[\s\S]{0,600}profiles:', vps_compose) is None,
)
hostinger_compose = read_repo_file('docker-compose.hostinger.yml')
expect(
    'CANARY: stack Hostinger CÓ service watchtower',
    re.search(r'^\s{2}watchtower:', hostinger_compose, re.M) is not None,
)
expect(
    'CANARY: Hostinger đặt WATCHTOWER_TOKEN cho app (thiếu là app tưởng không có Watchtower)',
    'WATCHTOWER_TOKEN' in hostinger_compose,
)
# Updating on a timer (without a click) must be OFF by default: switched on silently, the
# app would restart in the middle of background work, and nobody chose that.
for compose_name, compose_text in (
    ('docker-compose.yml', vps_compose),
    ('docker-compose.hostinger.yml', hostinger_compose),
):
    expect(
        f'{compose_name}: có cửa bật tự cập nhật theo chu kỳ',
        'WATCHTOWER_HTTP_API_PERIODIC_POLLS' in compose_text,
    )
    expect(
        f'CANARY: {compose_name} để tự cập nhật TẮT mặc định',
        'NAOTA_AUTO_UPDATE:-false' in compose_text,
    )

# The docs must give the same command; if they drift, people follow the docs and still get
# no button. `--profile update` is now the FALLBACK for old stacks rather than the main
# answer, yet it has to stay: someone on an old compose with no command to run is as stuck
# as before.
for doc_path in ('DEPLOY.md', 'docs/01-bat-dau-thiet-lap.md', 'docs/17-khac-phuc-su-co.md'):
    doc_text = read_repo_file(doc_path)
    expect(
        f'{doc_path} ghi đúng lệnh bật Watchtower cho stack cũ',
        'docker compose --profile update up -d' in doc_text,
    )
    expect(f'{doc_path} nói cách TỰ cập nhật khỏi bấm nút', 'NAOTA_AUTO_UPDATE' in doc_text)

troubleshooting = read_repo_file('docs', '17-khac-phuc-su-co.md')
expect(
    "tài liệu sự cố có bảng phân biệt ba kiểu 'not found'",
    all(
        error in troubleshooting
        for error in (
            'no configuration file provided',
            'docker: command not found',
            'is not a docker command',
        )
    ),
)

print('')
if failed_labels:
    print('THẤT BẠI ' + str(len(failed_labels)) + ': ' + ', '.join(failed_labels))
    sys.exit(1)
print('OK - test_nut_cap_nhat_ly_do: tất cả pass')
