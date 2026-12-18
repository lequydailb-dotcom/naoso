"""Deploy contract: the Environment form only asks the installer for what they must decide.

Run: python tests/run.py deploy_environment
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
from pathlib import Path
import re
import sys

import yaml


FAIL = []

HOSTINGER_FILE = 'docker-compose.hostinger.yml'
VPS_FILE = 'docker-compose.yml'

# Variables the image sets for itself; a compose file must never surface them again.
IMAGE_INTERNALS = {
    'BRAIN_PATH',
    'BRAINS_DIR',
    'CLAUDE_CWD',
    'NAOTA_DEPLOY_TARGET',
    'NAOTA_HOST',
    'NAOTA_PORT',
    'NAOTA_REQUIRE_LOGIN',
    'NAOTA_STATE_DIR',
    'OBSIDIAN_VAULT_PATH',
}
IMAGE_DEFAULTS = (
    'NAOTA_HOST=0.0.0.0',
    'NAOTA_PORT=7777',
    'NAOTA_STATE_DIR=/data/state',
    'BRAINS_DIR=/brains',
    'OBSIDIAN_VAULT_PATH=/data/vault',
    'CLAUDE_CWD=/app',
)


def check(label, cond) -> None:
    print(('PASS' if cond else 'FAIL') + ': ' + label)
    if not cond:
        FAIL.append(label)


def repo_text(name):
    return (ROOT / name).read_text(encoding='utf-8')


def naota_service(name):
    return yaml.safe_load(repo_text(name))['services']['naota']


def env_keys(service):
    return set((service.get('environment') or {}).keys())


# --- Hostinger template --------------------------------------------------------------
# The thing that costs the installer a form field is a `${...}` reference, not an env key.
# WATCHTOWER_TOKEN sits in the app's environment (the app reads it to call Watchtower) but
# its value is hard-coded, so Docker Manager shows no input box for it.
hostinger = naota_service(HOSTINGER_FILE)
hostinger_env = env_keys(hostinger)
hostinger_src = repo_text(HOSTINGER_FILE)
check(
    'Hostinger chỉ hiện ba trường nhập có ý nghĩa',
    hostinger_env
    == {'DOMAIN_NAME', 'NAOTA_ADMIN_USER', 'NAOTA_ADMIN_PASSWORD', 'WATCHTOWER_TOKEN'},
)
check(
    'CANARY: token Watchtower đóng cứng, không thành một ô nhập nữa',
    '${WATCHTOWER_TOKEN' not in hostinger_src,
)
check(
    'biến target Hostinger được giấu khỏi form Environment',
    'NAOTA_DEPLOY_TARGET=hostinger' in ' '.join(hostinger.get('command') or []),
)
check('Hostinger không lộ biến kỹ thuật', not (hostinger_env & IMAGE_INTERNALS))
check(
    'Hostinger không tạo thêm trường COMPOSE_PROJECT_NAME',
    '${COMPOSE_PROJECT_NAME' not in hostinger_src,
)

# Two knobs make it possible to run several Naota copies on one VPS: NAOTA_NAME (container
# plus Traefik router/service name) and NAOTA_HOST_PORT (host port). The app never reads
# them, so they are absent from `environment`, yet their `${...}` makes Docker Manager show
# a box. That cost is accepted on purpose and kept minimal: Traefik and Docker name these
# machine-wide, so they cannot be derived from the other fields. Both have defaults, so the
# first install can leave them empty and behaves exactly as before.
multi_install_knobs = {'NAOTA_NAME', 'NAOTA_HOST_PORT'}
# A third knob arrived with the watchtower service: NAOTA_AUTO_UPDATE, which lives in the
# watchtower environment rather than the app's. Unlike the token it is a real choice for
# the installer (restart automatically on a new release or press the button), the same
# kind of decision as the three main fields. Every box has to earn its place.
auto_update_knobs = {'NAOTA_AUTO_UPDATE'}
referenced_vars = set(re.findall(r'\$\{([A-Z0-9_]+)', hostinger_src))
check(
    'Hostinger chỉ tham chiếu ba biến nhập liệu + hai núm cài nhiều bản + núm tự cập nhật',
    referenced_vars
    == (hostinger_env - {'WATCHTOWER_TOKEN'}) | multi_install_knobs | auto_update_knobs,
)
check(
    'NAOTA_AUTO_UPDATE có mặc định TẮT → bỏ trống là hành vi cũ, không ai bị tự restart bất ngờ',
    '${NAOTA_AUTO_UPDATE:-false}' in hostinger_src,
)
for knob, default in (('NAOTA_NAME', 'naota'), ('NAOTA_HOST_PORT', '7777')):
    check(
        f'{knob} có mặc định ({default}) → cài bản đầu bỏ trống vẫn chạy y như trước',
        f'${{{knob}:-{default}}}' in hostinger_src,
    )

# --- Plain VPS compose -----------------------------------------------------------------
# This block once held only WATCHTOWER_TOKEN, which left compose users no way to preset the
# admin: they always had to read the setup code from `docker compose logs naota`. The admin
# pair is user input of the same kind as the Hostinger fields, so it belongs here.
vps_env = env_keys(naota_service(VPS_FILE))
vps_src = repo_text(VPS_FILE)
check(
    'VPS production giữ token Watchtower + hai trường tài khoản quản trị',
    vps_env == {'WATCHTOWER_TOKEN', 'NAOTA_ADMIN_USER', 'NAOTA_ADMIN_PASSWORD'},
)
check('VPS production vẫn không lặp lại biến kỹ thuật của image', not (vps_env & IMAGE_INTERNALS))
check(
    'và hai trường admin đọc từ .env cạnh compose, có mặc định rỗng',
    '${NAOTA_ADMIN_USER:-}' in vps_src and '${NAOTA_ADMIN_PASSWORD:-}' in vps_src,
)

# --- Build compose and image -------------------------------------------------------------
check(
    'compose build không lặp mặc định Docker image',
    not naota_service('docker-compose.build.yml').get('environment'),
)
dockerfile = repo_text('Dockerfile')
for default_line in IMAGE_DEFAULTS:
    check('Docker image vẫn có mặc định ' + default_line, default_line in dockerfile)

# --- Documentation -------------------------------------------------------------------------
docs = '\n'.join(
    repo_text(name) for name in ('docs/i18n/vi/README.md', 'DEPLOY.md', 'docs/16-cau-hinh-env.md')
)
check(
    'tài liệu nói rõ ba trường Hostinger',
    all(name in docs for name in ('DOMAIN_NAME', 'NAOTA_ADMIN_USER', 'NAOTA_ADMIN_PASSWORD'))
    and 'chỉ còn 3 trường' in docs,
)

if FAIL:
    print('\nFAILED:', ', '.join(FAIL))
    sys.exit(1)
print('\nOK - test_deploy_environment: tất cả pass')
