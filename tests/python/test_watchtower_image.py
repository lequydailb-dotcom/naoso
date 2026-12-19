"""The Watchtower we ship has to be a build that still speaks to today's Docker Engine.

Run: python tests/run.py watchtower_image

The symptom: on new installs the "Cập nhật ngay" (update now) button did nothing. On a Hostinger
VPS the `naota-watchtower` container logged:
    client version 1.25 is too old. Minimum supported API version is 1.40
The stock `containrrr/watchtower` image talks Docker API 1.25 and its repo is archived, so the
container restarted in a loop, the app never reached `watchtower:8080`, and the button was dead on
EVERY new machine. The `nicholas-fedor/watchtower` fork negotiates the API version on its own.
"""

from _paths import ROOT  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import sys

import yaml

COMPOSE_FILES = ('docker-compose.yml', 'docker-compose.hostinger.yml')
MAINTAINED_FORK = 'ghcr.io/nicholas-fedor/watchtower'

FAIL = []


def check(label, ok):
    print(('PASS' if ok else 'FAIL') + ': ' + label)
    if not ok:
        FAIL.append(label)


def load_watchtower(compose_name):
    """The watchtower service block of one compose file, plus its image and environment."""
    document = yaml.safe_load((ROOT / compose_name).read_text(encoding='utf-8'))
    service = document['services']['watchtower']
    return str(service['image']), service.get('environment') or {}


def api_endpoints(environment):
    listed = str(environment.get('WATCHTOWER_HTTP_API_ENDPOINTS', ''))
    return listed.replace(',', ' ').split()


def check_compose(compose_name):
    image, environment = load_watchtower(compose_name)
    check(
        f'CANARY {compose_name}: not the archived containrrr/watchtower (stuck on Docker API 1.25)',
        'containrrr' not in image,
    )
    check(f'{compose_name}: uses the maintained fork', image.startswith(MAINTAINED_FORK))
    # Tracking `:latest` would bring in v2, which removes the old HTTP API variables, and the
    # button would quietly break again.
    check(f'{compose_name}: pinned to major 1, not floating on latest', image.endswith(':1'))
    # The app sends POST http://watchtower:8080/v1/update with a Bearer token (server/main.py).
    check(
        f'{compose_name}: the HTTP API update endpoint is enabled',
        'update' in api_endpoints(environment),
    )
    has_token = bool(environment.get('WATCHTOWER_HTTP_API_TOKEN'))
    check(f'{compose_name}: the HTTP API has a token', has_token)
    # A pinned DOCKER_API_VERSION only delays the problem: Docker keeps raising its minimum and
    # the pin breaks again on the next raise.
    check(
        f'{compose_name}: DOCKER_API_VERSION is not hard-pinned',
        'DOCKER_API_VERSION' not in environment,
    )


for name in COMPOSE_FILES:
    check_compose(name)

if FAIL:
    print('\nFAILED:', ', '.join(FAIL))
    sys.exit(1)
print('\nOK - test_watchtower_image: tất cả pass')
