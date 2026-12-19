"""Deploy contract: the Environment form asks the installer only what they really have to decide.

Run: python tests/run.py deploy_environment
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import re
import sys

import yaml


failures = []

HOSTINGER_COMPOSE = 'docker-compose.hostinger.yml'
VPS_COMPOSE = 'docker-compose.yml'

# The image sets these itself; no compose file may expose them again.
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
ADMIN_FIELDS = {'NAOTA_ADMIN_USER', 'NAOTA_ADMIN_PASSWORD'}


def check(label, passed) -> None:
    print(('PASS' if passed else 'FAIL') + ': ' + label)
    if not passed:
        failures.append(label)


def read_repo(rel_path):
    return (ROOT / rel_path).read_text(encoding='utf-8')


def app_service(compose_file):
    return yaml.safe_load(read_repo(compose_file))['services']['naota']


def environment_names(service):
    return set((service.get('environment') or {}).keys())


# Hostinger template.
# What costs the installer a form field is a `${...}` reference, not an environment key.
# WATCHTOWER_TOKEN is in the app's environment (the app uses it to call Watchtower), but its value
# is fixed in the file, so Docker Manager shows no input for it.
hostinger = app_service(HOSTINGER_COMPOSE)
hostinger_names = environment_names(hostinger)
hostinger_text = read_repo(HOSTINGER_COMPOSE)
check(
    'Hostinger shows only the three meaningful input fields',
    hostinger_names == {'DOMAIN_NAME', 'WATCHTOWER_TOKEN'} | ADMIN_FIELDS,
)
check(
    'CANARY: the Watchtower token is fixed and no longer an input box',
    '${WATCHTOWER_TOKEN' not in hostinger_text,
)
start_command = ' '.join(hostinger.get('command') or [])
check(
    'the Hostinger target variable is kept off the Environment form',
    'NAOTA_DEPLOY_TARGET=hostinger' in start_command,
)
check('Hostinger exposes no technical variable', not (hostinger_names & IMAGE_INTERNALS))
check(
    'Hostinger adds no COMPOSE_PROJECT_NAME field',
    '${COMPOSE_PROJECT_NAME' not in hostinger_text,
)

# Running several Naota copies on one VPS needs two knobs: NAOTA_NAME (container plus Traefik
# router/service name) and NAOTA_HOST_PORT (port on the host). The app never reads them, so they
# are not in `environment`, yet their `${...}` makes Docker Manager draw a box. That price is paid
# on purpose and kept small: Traefik and Docker name these per machine, so nothing else can derive
# them. Both have defaults, so a first install can leave them empty and behaves as before.
MULTI_COPY_KNOBS = {'NAOTA_NAME', 'NAOTA_HOST_PORT'}
# The watchtower service brought a third knob, NAOTA_AUTO_UPDATE, in watchtower's environment
# rather than the app's. Unlike the token it is a genuine choice (restart on each new release, or
# press the button), the same kind of decision as the three main fields. Each box must earn its
# place.
AUTO_UPDATE_KNOB = {'NAOTA_AUTO_UPDATE'}
referenced = set(re.findall(r'\$\{([A-Z0-9_]+)', hostinger_text))
expected_references = (hostinger_names - {'WATCHTOWER_TOKEN'}) | MULTI_COPY_KNOBS | AUTO_UPDATE_KNOB
check(
    'Hostinger references only the three inputs, the two multi-copy knobs and the auto-update knob',
    referenced == expected_references,
)
check(
    'NAOTA_AUTO_UPDATE defaults to OFF, so leaving it empty keeps the old behaviour (no surprise restarts)',
    '${NAOTA_AUTO_UPDATE:-false}' in hostinger_text,
)
for knob, fallback in (('NAOTA_NAME', 'naota'), ('NAOTA_HOST_PORT', '7777')):
    check(
        f'{knob} has a default ({fallback}), so a first install left empty runs as before',
        '${' + knob + ':-' + fallback + '}' in hostinger_text,
    )

# Plain VPS compose.
# This block once held nothing but WATCHTOWER_TOKEN, so compose users could not preset the admin
# and always had to fish the setup code out of `docker compose logs naota`. The admin pair is user
# input just like the Hostinger fields, so it belongs here.
vps_names = environment_names(app_service(VPS_COMPOSE))
vps_text = read_repo(VPS_COMPOSE)
check(
    'production VPS keeps the Watchtower token plus the two admin account fields',
    vps_names == {'WATCHTOWER_TOKEN'} | ADMIN_FIELDS,
)
check(
    "production VPS still does not repeat the image's technical variables",
    not (vps_names & IMAGE_INTERNALS),
)
check(
    'and the two admin fields come from the .env beside compose, defaulting to empty',
    '${NAOTA_ADMIN_USER:-}' in vps_text and '${NAOTA_ADMIN_PASSWORD:-}' in vps_text,
)

# Build compose and the image.
check(
    "the build compose does not repeat the Docker image's defaults",
    not app_service('docker-compose.build.yml').get('environment'),
)
dockerfile = read_repo('Dockerfile')
for default_line in IMAGE_DEFAULTS:
    check('the Docker image still sets ' + default_line, default_line in dockerfile)

# Documentation.
DOC_FILES = ('docs/i18n/vi/README.md', 'DEPLOY.md', 'docs/16-cau-hinh-env.md')
docs = '\n'.join(read_repo(rel_path) for rel_path in DOC_FILES)
check(
    'the docs spell out the three Hostinger fields',
    all(name in docs for name in ('DOMAIN_NAME', 'NAOTA_ADMIN_USER', 'NAOTA_ADMIN_PASSWORD'))
    and 'chỉ còn 3 trường' in docs,
)

if failures:
    print('\nFAILED:', ', '.join(failures))
    sys.exit(1)
print('\nOK - test_deploy_environment: all passed')
