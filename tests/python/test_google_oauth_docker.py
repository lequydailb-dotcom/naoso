"""Google Workspace sign-in when Naota runs in Docker on a desktop machine.

Run with: python tests/run.py google_oauth_docker

workspace-mcp catches the Google sign-in result at http://localhost:8000/oauth2callback. With
Naota in a container that listener sits on the CONTAINER's loopback while the browser runs on the
user's machine, so clicking Allow ends in ERR_CONNECTION_REFUSED. The fix has three parts and
this test holds all of them:
  1. In Docker the workspace-mcp connection listens on every container address but still sends
     Google back to localhost:8000 (a "desktop app" OAuth client accepts any loopback port).
  2. docker-compose.google.yml publishes port 8000 to that machine ONLY; update.sh keeps the file
     in play while the port is open.
  3. The first Connect click inside Docker explains what to do instead of hitting a dead end.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-gdocker-'))

import deploy_info  # noqa: E402
import main  # noqa: E402
import mcp_store  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if not passed and detail else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


# Part 1: the env handed to workspace-mcp.
connection_id, add_error = mcp_store.add_connection(
    'google-workspace',
    {
        'label': 'test',
        'fields': {'client_id': 'x.apps.googleusercontent.com', 'client_secret': 'GOCSPX-test'},
    },
)
check('a test Google Workspace connection can be added', bool(connection_id), str(add_error))


def connection_env():
    for entry in mcp_store.resolved(enabled_only=False):
        if entry['id'] == connection_id:
            return entry.get('env') or {}
    return {}


real_deploy_mode = deploy_info.deploy_mode
try:
    deploy_info.deploy_mode = lambda: 'native'
    env = connection_env()
    check(
        'a normal install changes nothing (the listener stays on the default loopback)',
        'WORKSPACE_MCP_BASE_URI' not in env and 'GOOGLE_OAUTH_REDIRECT_URI' not in env,
    )

    deploy_info.deploy_mode = lambda: 'docker'
    env = connection_env()
    check(
        'Docker: the listener binds every container address',
        env.get('WORKSPACE_MCP_BASE_URI') == 'http://0.0.0.0',
    )
    check(
        "Docker: Google still returns to localhost:8000 on the user's machine",
        env.get('GOOGLE_OAUTH_REDIRECT_URI') == 'http://localhost:8000/oauth2callback',
    )
    check(
        'Docker: links from workspace-mcp point at an address the browser can open',
        env.get('WORKSPACE_EXTERNAL_URL') == 'http://localhost:8000',
    )
    check(
        "Docker: the package's required variable (http callback) is kept",
        env.get('OAUTHLIB_INSECURE_TRANSPORT') == '1',
    )
finally:
    deploy_info.deploy_mode = real_deploy_mode
    mcp_store.delete_connection(connection_id)


# Part 2: compose files and update.sh.
def repo_text(name):
    return (ROOT / name).read_text(encoding='utf-8')


google_compose = repo_text('docker-compose.google.yml')
check(
    'docker-compose.google.yml publishes port 8000 to this machine only',
    '"127.0.0.1:8000:8000"' in google_compose,
)
check('the file warns against using it on a VPS', 'VPS' in google_compose)
update_script = repo_text('update.sh')
check(
    'update.sh keeps port 8000 when the container already publishes it',
    'docker port "$NAME" 8000' in update_script and '-f docker-compose.google.yml' in update_script,
)
check(
    'the main docker-compose.yml does not publish 8000 (a machine using that port can still run Naota)',
    ':8000' not in repo_text('docker-compose.yml'),
)


# Part 3: the hint shown on Connect.
class FakeRequest:
    """Just enough of a Starlette request for connect_add."""

    def __init__(self, body, host='localhost:7777'):
        self._body = body
        self.url = type('U', (), {'scheme': 'http', 'netloc': host})()
        self.headers = {}

    async def json(self):
        return self._body


def connect_google(host='localhost:7777'):
    request = FakeRequest({'connector_id': 'google-workspace', 'fields': {}}, host=host)
    return asyncio.run(main.connect_add(request))


real_main_mode = main._deploy_mode
try:
    main._deploy_mode = lambda: 'docker'
    reply = connect_google()
    check(
        'Docker opened on the same machine: explains opening port 8000 and allows a retry',
        reply.get('ok') is False
        and reply.get('can_force') is True
        and 'docker-compose.google.yml' in (reply.get('error') or ''),
    )
    reply = connect_google(host='naota.example.com')
    message = reply.get('error') or ''
    check(
        'Docker behind a public domain: still the hint to use the Calendar/Gmail cards',
        'VPS' in message and 'docker-compose.google.yml' not in message,
    )
finally:
    main._deploy_mode = real_main_mode

print()
if failed_checks:
    print('FAILED: ' + ', '.join(failed_checks))
    sys.exit(1)
print('All passed')
