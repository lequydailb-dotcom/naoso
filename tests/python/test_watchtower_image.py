"""The bundled Watchtower must be a build that can still talk to a current Docker Engine.

Run: python tests/run.py watchtower_image

How it surfaced: on fresh installs the "Cập nhật ngay" (update now) button did nothing. The
`naota-watchtower` container log on a Hostinger VPS said:
    client version 1.25 is too old. Minimum supported API version is 1.40
The default `containrrr/watchtower` image speaks Docker API 1.25 and that repo is archived, so the
container kept restarting, the app could not reach `watchtower:8080`, and the update button was
dead on EVERY new machine. The `nicholas-fedor/watchtower` fork negotiates the API version itself.
"""

from _paths import ROOT  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import sys

import yaml

COMPOSE_FILES = ('docker-compose.yml', 'docker-compose.hostinger.yml')

FAIL = []


def check(label, ok):
    print(('PASS' if ok else 'FAIL') + ': ' + label)
    if not ok:
        FAIL.append(label)


def watchtower_service(compose_name):
    compose = yaml.safe_load((ROOT / compose_name).read_text(encoding='utf-8'))
    return compose['services']['watchtower']


def enabled_endpoints(environment):
    raw = str(environment.get('WATCHTOWER_HTTP_API_ENDPOINTS', ''))
    return raw.replace(',', ' ').split()


def check_compose(compose_name):
    service = watchtower_service(compose_name)
    image = str(service['image'])
    environment = service.get('environment') or {}

    check(
        f'CANARY {compose_name}: KHÔNG dùng containrrr/watchtower (archive, kẹt Docker API 1.25)',
        'containrrr' not in image,
    )
    check(
        f'{compose_name}: dùng bản fork còn bảo trì',
        image.startswith('ghcr.io/nicholas-fedor/watchtower'),
    )
    # Following `:latest` would pull v2, which drops the old-style HTTP API variables, and the
    # button would die again with nobody noticing.
    check(f'{compose_name}: ghim major 1, không trôi theo latest', image.endswith(':1'))
    # The app calls POST http://watchtower:8080/v1/update with a Bearer token (server/main.py, /update).
    check(
        f'{compose_name}: bật endpoint update của HTTP API',
        'update' in enabled_endpoints(environment),
    )
    check(
        f'{compose_name}: có token cho HTTP API', bool(environment.get('WATCHTOWER_HTTP_API_TOKEN'))
    )
    # Pinning DOCKER_API_VERSION only buys time: Docker keeps raising its minimum, and a pin breaks
    # again the next time it does.
    check(
        f'{compose_name}: không ghim cứng DOCKER_API_VERSION',
        'DOCKER_API_VERSION' not in environment,
    )


for compose_name in COMPOSE_FILES:
    check_compose(compose_name)

if FAIL:
    print('\nFAILED:', ', '.join(FAIL))
    sys.exit(1)
print('\nOK - test_watchtower_image: tất cả pass')
