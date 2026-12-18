"""Google Workspace sign-in when Naota runs in Docker on a desktop machine.

    python tests/run.py google_oauth_docker

workspace-mcp receives the Google sign-in result at http://localhost:8000/oauth2callback. With
Naota in a container, that receiver listens on the CONTAINER's loopback while the browser sits on
the user's machine, so pressing Allow ends in ERR_CONNECTION_REFUSED. The fix has three parts and
this test holds all three:
  1. In Docker the workspace-mcp connection listens on every container address but still sends
     Google back to localhost:8000 (a "desktop app" OAuth client accepts any loopback port).
  2. docker-compose.google.yml publishes port 8000 to the local machine ONLY; update.sh keeps
     that file in use while the port is published.
  3. The first press of Connect inside Docker tells the user what to do instead of hitting a dead
     end.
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

_failures = []


def expect(name, cond, detail=''):
    note = f'  [{detail}]' if not cond and detail else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _failures.append(name)


def read_root_file(name):
    return (ROOT / name).read_text(encoding='utf-8')


# -- 1. The workspace-mcp connection's environment --
connection_id, add_error = mcp_store.add_connection(
    'google-workspace',
    {
        'label': 'test',
        'fields': {'client_id': 'x.apps.googleusercontent.com', 'client_secret': 'GOCSPX-test'},
    },
)
expect('thêm được kết nối Google Workspace để thử', bool(connection_id), str(add_error))


def connection_env():
    matches = [
        item for item in mcp_store.resolved(enabled_only=False) if item['id'] == connection_id
    ]
    return (matches[0].get('env') or {}) if matches else {}


# (label, variable, value expected in Docker)
DOCKER_ENV = (
    ('Docker: chỗ hứng nghe mọi địa chỉ của container', 'WORKSPACE_MCP_BASE_URI', 'http://0.0.0.0'),
    (
        'Docker: Google vẫn trả về localhost:8000 trên máy người dùng',
        'GOOGLE_OAUTH_REDIRECT_URI',
        'http://localhost:8000/oauth2callback',
    ),
    (
        'Docker: link workspace-mcp đưa ra trỏ về địa chỉ trình duyệt mở được',
        'WORKSPACE_EXTERNAL_URL',
        'http://localhost:8000',
    ),
    (
        'Docker: không mất biến bắt buộc của gói (callback http)',
        'OAUTHLIB_INSECURE_TRANSPORT',
        '1',
    ),
)

real_deploy_mode = deploy_info.deploy_mode
try:
    deploy_info.deploy_mode = lambda: 'native'
    native_env = connection_env()
    expect(
        'cài thường: không đổi gì (chỗ hứng vẫn là loopback mặc định)',
        'WORKSPACE_MCP_BASE_URI' not in native_env
        and 'GOOGLE_OAUTH_REDIRECT_URI' not in native_env,
    )
    deploy_info.deploy_mode = lambda: 'docker'
    docker_env = connection_env()
    for label, variable, wanted in DOCKER_ENV:
        expect(label, docker_env.get(variable) == wanted)
finally:
    deploy_info.deploy_mode = real_deploy_mode
    mcp_store.delete_connection(connection_id)

# -- 2. Compose files and update.sh --
google_compose = read_root_file('docker-compose.google.yml')
expect(
    'docker-compose.google.yml mở cổng 8000 chỉ cho chính máy đó',
    '"127.0.0.1:8000:8000"' in google_compose,
)
expect('file nhắc không dùng trên VPS', 'VPS' in google_compose)
update_script = read_root_file('update.sh')
expect(
    'update.sh giữ cổng 8000 khi container đang mở nó',
    'docker port "$NAME" 8000' in update_script and '-f docker-compose.google.yml' in update_script,
)
expect(
    'docker-compose.yml chính không tự mở cổng 8000 (máy đang dùng cổng đó vẫn chạy được Naota)',
    ':8000' not in read_root_file('docker-compose.yml'),
)


# -- 3. The hint shown when Connect is pressed --
class FakeRequest:
    def __init__(self, body, host='localhost:7777'):
        self._body = body
        self.url = type('U', (), {'scheme': 'http', 'netloc': host})()
        self.headers = {}

    async def json(self):
        return self._body


def press_connect(host='localhost:7777'):
    body = {'connector_id': 'google-workspace', 'fields': {}}
    return asyncio.run(main.connect_add(FakeRequest(body, host=host)))


real_main_mode = main._deploy_mode
try:
    main._deploy_mode = lambda: 'docker'
    local_reply = press_connect()
    expect(
        'Docker, mở Naota trên chính máy đó: nói rõ phải mở cổng 8000 và cho bấm lại',
        local_reply.get('ok') is False
        and local_reply.get('can_force') is True
        and 'docker-compose.google.yml' in (local_reply.get('error') or ''),
    )
    public_error = press_connect(host='naota.example.com').get('error') or ''
    expect(
        'Docker qua tên miền công khai: vẫn là lời nhắc dùng thẻ Lịch/Gmail',
        'VPS' in public_error and 'docker-compose.google.yml' not in public_error,
    )
finally:
    main._deploy_mode = real_main_mode

print()
if _failures:
    print('FAILED: ' + ', '.join(_failures))
    sys.exit(1)
print('All passed')
