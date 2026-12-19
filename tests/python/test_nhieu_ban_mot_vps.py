"""Several Naota copies must be able to live on one VPS, each behind its own address.

Run alone:  python tests/run.py nhieu_ban
Plain Python only: no pytest, no Docker daemon, no network.

The server itself was ready for this long ago, because NAOTA_PORT and NAOTA_STATE_DIR come from
the environment. What blocked a second copy was the install files, and every blocker had the same
shape: a name or number written in literally where Docker, Traefik or systemd treat it as unique
for the whole machine. The five such names:

  1. `container_name: naota`             second `up` fails, "name is already in use"
  2. host port `7777:7777`               second copy fails, "port is already allocated"
  3. Traefik router/service `naota`      the later copy replaces the earlier one's routing
  4. `/etc/systemd/system/naota.service` install.sh of copy two rewrites copy one's unit
  5. `~/.codex/naota.config.toml`        two native copies sharing $HOME overwrite each
     other's profile, so Codex of copy A quietly talks to the hub of copy B. Nothing shows it.

Each one is pinned below. Just as important: with every variable left empty the files must
render exactly as before, so somebody running a single copy has nothing to change.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys

import yaml

problems = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        problems.append(label)


COMPOSE_VAR = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)(?::([-?+])([^}]*))?\}')


def expand(text, env):
    """Substitute ${VAR}, ${VAR:-default}, ${VAR:?message} and ${VAR:+alternate} the way docker
    compose does. Done by hand so CI machines without Docker can still run the file.
    """

    def replace(match):
        name, operator, operand = match.groups()
        value = env.get(name, '')
        if operator == '+':
            # Used for the Traefik Host(...) label, present only when DOMAIN_NAME is set.
            return operand if value else ''
        if value:
            return value
        return operand if operator == '-' else ''

    return COMPOSE_VAR.sub(replace, text)


def read(name):
    return (ROOT / name).read_text(encoding='utf-8')


def load(name, env=None):
    return yaml.safe_load(expand(read(name), env or {}))


SECOND_COPY = {
    'NAOTA_NAME': 'naota-shop',
    'NAOTA_HOST_PORT': '7778',
    'NAOTA_BIND': '127.0.0.1',
    'DOMAIN_NAME': 'shop.tencuaban.com',
}


# Part 1: nothing set, so every compose file behaves exactly as it always did.
for compose_file in (
    'docker-compose.yml',
    'docker-compose.build.yml',
    'docker-compose.hostinger.yml',
):
    app = load(compose_file)['services']['naota']
    check(f"{compose_file}: mặc định vẫn là container 'naota'", app['container_name'] == 'naota')
    public_default = [
        port
        for port in map(str, app['ports'])
        if port.endswith('7777:7777') and not port.startswith('127.')
    ]
    check(f'{compose_file}: mặc định vẫn nghe cổng 7777 công khai', bool(public_default))


# Part 2: the second copy's variables set, so every machine-wide name is its own.
plain = load('docker-compose.yml', SECOND_COPY)['services']
app_ports = [str(port) for port in plain['naota']['ports']]
check('compose VPS: container mang tên của bản', plain['naota']['container_name'] == 'naota-shop')
check('compose VPS: cổng máy chủ đổi theo bản', any('7778:7777' in port for port in app_ports))
check(
    'compose VPS: chỉ MỘT binding cổng (khai thêm ở override là Docker báo cổng đã chiếm)',
    len(app_ports) == 1,
)
check(
    'compose VPS: tunnel mang tên của bản',
    plain['tunnel']['container_name'] == 'naota-shop-tunnel',
)
check(
    'compose VPS: watchtower mang tên của bản',
    plain['watchtower']['container_name'] == 'naota-shop-watchtower',
)
# A Watchtower pinned to "naota" would update and restart some other copy's container.
check(
    'compose VPS: watchtower theo dõi ĐÚNG container của bản mình',
    str(plain['watchtower']['command']).strip() == 'naota-shop',
)

# The Hostinger stack needs the same separation: a clashing container name kills the second
# deploy, and a Watchtower aimed at the bare name restarts a neighbour's container.
hostinger = load('docker-compose.hostinger.yml', SECOND_COPY)['services']
updater = hostinger['watchtower']
check(
    'Hostinger: watchtower mang tên của bản', updater['container_name'] == 'naota-shop-watchtower'
)
check(
    'Hostinger: watchtower theo dõi ĐÚNG container của bản mình',
    str(updater['command']).strip() == 'naota-shop',
)
check(
    'Hostinger: watchtower KHÔNG mở ra Traefik (container nội bộ)',
    'traefik.enable=false' in ' '.join(updater.get('labels') or []),
)

hosted_app = hostinger['naota']
check('Hostinger: container mang tên của bản', hosted_app['container_name'] == 'naota-shop')
check(
    'Hostinger: cổng dự phòng đổi theo bản',
    any('7778:7777' in str(port) for port in hosted_app['ports']),
)
traefik_labels = ' '.join(hosted_app['labels'])
expected_label_parts = (
    'routers.naota-shop.rule',
    'routers.naota-shop.service=naota-shop',
    'services.naota-shop.loadbalancer',
)
for part in expected_label_parts:
    check(f'Hostinger: nhãn Traefik mang tên của bản ({part})', part in traefik_labels)
check(
    'Hostinger: nhãn Traefik lái đúng tên miền của bản',
    'Host(`shop.tencuaban.com`)' in traefik_labels,
)
check(
    "Hostinger: KHÔNG còn router tên trần 'naota' khi đã đặt NAOTA_NAME",
    'routers.naota.' not in traefik_labels,
)


# Part 3: one shared proxy per machine, defined outside every copy.
proxy_file = load('docker-compose.proxy.yml')
proxy = proxy_file['services']['proxy']
proxy_volumes = [str(volume) for volume in proxy['volumes']]
check('proxy: giữ cổng 80 và 443', {'80:80', '443:443'} <= {str(port) for port in proxy['ports']})
check(
    'proxy: chỉ đọc Docker socket (:ro), không cấp quyền ghi',
    any('/var/run/docker.sock' in volume and volume.endswith(':ro') for volume in proxy_volumes),
)
check(
    'proxy: chỉ nhìn container trên mạng naota-web',
    proxy['environment']['CADDY_INGRESS_NETWORKS'] == 'naota-web',
)
check(
    'proxy: mạng naota-web là mạng NGOÀI (dựng một lần cho cả máy)',
    proxy_file['networks']['naota-web'].get('external') is True,
)
check(
    'proxy: giữ chứng chỉ trong volume (restart không xin lại, khỏi cạn rate-limit)',
    any(volume.startswith('proxy-data:') for volume in proxy_volumes),
)

overlay = load('docker-compose.multi.yml', SECOND_COPY)['services']['naota']
check(
    'multi: giữ CẢ mạng default (khai networks ở service là THAY danh sách, không cộng thêm)',
    set(overlay['networks']) == {'default', 'naota-web'},
)
check(
    'multi: gắn nhãn tên miền cho proxy tự phát hiện',
    overlay['labels']['caddy'] == 'shop.tencuaban.com',
)
check(
    'multi: nhãn trỏ đúng cổng trong container',
    '7777' in str(overlay['labels']['caddy.reverse_proxy']),
)
# Compose appends `ports` across files instead of replacing them, the costliest trap here.
check(
    'multi: KHÔNG khai lại ports (nối chồng là hai binding cùng một cổng)', 'ports' not in overlay
)
multi_source = read('docker-compose.multi.yml')
check(
    'multi: thu cổng về loopback bằng biến NAOTA_BIND ở file gốc',
    'NAOTA_BIND' in read('docker-compose.yml') and 'NAOTA_BIND' in multi_source,
)
check(
    'multi: thiếu DOMAIN_NAME thì báo lỗi rõ chứ không dựng site rỗng',
    '${DOMAIN_NAME:?' in multi_source,
)
check(
    'bản Caddy cũ nói rõ nó chỉ dành cho máy chạy MỘT bản',
    'MỘT BẢN NAOTA' in read('docker-compose.https.yml'),
)


# Part 4: a native install names its systemd unit and port after the copy.
installer = read('install.sh')
installer_needles = (
    ('install.sh: tên dịch vụ lấy từ NAOTA_NAME', 'SVC="${NAOTA_NAME:-naota}"'),
    ('install.sh: cổng lấy từ NAOTA_PORT', 'PORT="${NAOTA_PORT:-7777}"'),
    (
        'install.sh: ghi unit theo tên bản, không đè naota.service',
        '/etc/systemd/system/$SVC.service',
    ),
)
for label, needle in installer_needles:
    check(label, needle in installer)
check('install.sh: không còn --port 7777 đóng cứng', '--port 7777' not in installer)
check(
    'install.sh: chặn tên có ký tự lạ trước khi ghi vào /etc/systemd',
    'NAOTA_NAME may only contain' in installer,
)

updater_script = read('update.sh')
check('update.sh: đọc NAOTA_NAME từ .env của thư mục đang đứng', 'NAOTA_NAME' in updater_script)
check(
    "update.sh: restart ĐÚNG dịch vụ của bản mình, không phải 'naota' cứng",
    'systemctl restart "$NAME"' in updater_script,
)
check('update.sh: dò container theo tên bản', 'grep -qx "$NAME"' in updater_script)


# Part 5: Codex profiles of two copies sharing one $HOME must not overwrite each other.
# The hub is imported only now, after NAOTA_PORT is cleared, so it starts from the default port.
os.environ.pop('NAOTA_PORT', None)
import mcp_hub  # noqa: E402

check(
    "cổng mặc định giữ nguyên tên 'naota' (máy đang chạy không phải sinh file mới)",
    mcp_hub.codex_profile_name() == 'naota',
)
os.environ['NAOTA_PORT'] = '7778'
check('cổng khác => profile khác, không đè nhau', mcp_hub.codex_profile_name() == 'naota-7778')
check(
    'đường dẫn file đi theo tên profile',
    mcp_hub.codex_profile_path().name == 'naota-7778.config.toml',
)
os.environ.pop('NAOTA_PORT', None)
check('bỏ biến thì quay lại tên cũ', mcp_hub.codex_profile_name() == 'naota')

# The profile is written from two places (hub on, hub off). If they disagree on the name, Codex
# reads one file while Naota writes the other.
main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
hub_py = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
check(
    "main.py dùng chung hàm đặt tên của hub, không tự ghi 'naota'",
    'mcp_hub.codex_profile_path()' in main_py and 'mcp_hub.codex_profile_name()' in main_py,
)
check(
    'không còn đường dẫn naota.config.toml đóng cứng trong server/',
    'naota.config.toml"' not in main_py and 'naota.config.toml"' not in hub_py,
)


# Part 6: without a documented path the feature might as well not exist.
guides = read('DEPLOY.md') + read('docs/i18n/vi/README.md')
check('DEPLOY/README có mục cài nhiều bản', 'nhiều bản' in guides.lower())
for compose_file in ('docker-compose.proxy.yml', 'docker-compose.multi.yml'):
    check(f'tài liệu nhắc tới {compose_file}', compose_file in guides)

if problems:
    print(f'\nFAIL - test_nhieu_ban_mot_vps: {len(problems)} lỗi: {problems}')
    sys.exit(1)
print('\nOK - test_nhieu_ban_mot_vps: tất cả pass')
