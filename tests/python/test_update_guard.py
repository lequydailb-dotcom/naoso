"""The update guard revives Naota when an update leaves the container missing or stopped.

Run: python tests/run.py update_guard

Background (owner report 2026-11-13): Naota answered 404 right after updates. Watchtower stops
the old container, removes it, then creates the new one. On a VPS with a slow disk the removal
outlasted the 10 minutes Watchtower allows an update started from the button: Watchtower logged
"context deadline exceeded" and gave up before creating the new container, while Docker went on
to finish the removal. That left no Naota container at all. Reproduced with Watchtower v1.24.0
against a real Docker daemon.

docker/guard.py runs next to Watchtower (the `guard` service in both compose files) and
recreates or restarts Naota in exactly those states. CI has no Docker daemon, so this test runs
the guard against an in-memory Docker that answers the same API calls.
"""

from _paths import ROOT  # noqa: E402,F401  (also points tempfile at a per-run folder)
import ast
import copy
import http.server
import importlib.util
import io
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import tokenize

import yaml

FAIL = []


def check(label, passed):
    print(('PASS' if passed else 'FAIL') + ': ' + label)
    if not passed:
        FAIL.append(label)


def load_module(name, path):
    module_spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


guard = load_module('naota_guard', ROOT / 'docker' / 'guard.py')
SOCKET_API = guard.api  # the real transport, put back for section 5
guard.STORE = tempfile.mkdtemp()
guard.GRACE = 120
guard.log = lambda msg: None

OLD_IMAGE = 'sha256:' + '1' * 64
NEW_IMAGE = 'sha256:' + '2' * 64
REF = 'ghcr.io/vuongtex/naota:latest'
ORIGINAL_ID = 'a' * 64
FIRST_CREATED_ID = '1' * 64
ANON_BRAINS_VOLUME = 'f' * 64
PAST_GRACE = 121  # seconds; one more than guard.GRACE

# What the old image itself defines (Dockerfile ENV, CMD, VOLUME, EXPOSE, LABEL).
IMAGE_CONFIG = {
    'Env': ['PATH=/usr/local/bin:/usr/bin', 'NAOTA_PORT=7777', 'NAOTA_CODEX_SANDBOX=off'],
    'Cmd': ['sh', '-c', 'python -m uvicorn main:app'],
    'Entrypoint': ['/usr/bin/tini', '--', '/app/docker/entrypoint.sh'],
    'WorkingDir': '/app',
    'User': 'naota',
    'Labels': {
        'org.opencontainers.image.title': 'NAOTA',
        'org.opencontainers.image.version': '0.556.2',
    },
    'Volumes': {'/data': {}, '/brains': {}, '/home/naota/.claude': {}, '/home/naota/.codex': {}},
    'ExposedPorts': {'7777/tcp': {}},
    'Healthcheck': {'Test': ['CMD-SHELL', 'python -c probe || exit 1']},
}

NAMED_VOLUMES = (
    ('naota_naota-data', '/data'),
    ('naota_claude-auth', '/home/naota/.claude'),
    ('naota_codex-auth', '/home/naota/.codex'),
)


def naota_inspect(cid=ORIGINAL_ID, image=OLD_IMAGE, state='running', cmd=None):
    """Docker's inspect output for a container made by docker-compose.multi.yml."""
    compose_labels = {
        'com.docker.compose.project': 'naota',
        'com.docker.compose.service': 'naota',
        'com.docker.compose.image': image,
        'traefik.enable': 'true',
    }
    config = {
        'Hostname': cid[:12],
        'Image': REF,
        'MacAddress': '02:42:ac:11:00:02',
        'Env': ['WATCHTOWER_TOKEN=naota-update', 'NAOTA_ADMIN_USER=admin'] + IMAGE_CONFIG['Env'],
        'Cmd': cmd or IMAGE_CONFIG['Cmd'],
        'Entrypoint': IMAGE_CONFIG['Entrypoint'],
        'WorkingDir': '/app',
        'User': 'naota',
        'Labels': dict(IMAGE_CONFIG['Labels'], **compose_labels),
        'Volumes': IMAGE_CONFIG['Volumes'],
        'ExposedPorts': {'7777/tcp': {}},
        'Healthcheck': {'Test': ['CMD', 'python', '-c', 'compose probe'], 'Interval': 30000000000},
    }
    host_config = {
        'NetworkMode': 'naota_default',
        'RestartPolicy': {'Name': 'unless-stopped'},
        'PortBindings': {'7777/tcp': [{'HostIp': '0.0.0.0', 'HostPort': '7777'}]},
        'Binds': None,
        'Mounts': [
            {'Type': 'volume', 'Source': source, 'Target': target}
            for source, target in NAMED_VOLUMES
        ],
    }
    mounts = [
        {'Type': 'volume', 'Name': source, 'Destination': target, 'RW': True}
        for source, target in NAMED_VOLUMES
    ]
    # Nothing in this stack mounts /brains, so Docker made an anonymous volume from the
    # image's VOLUME line.
    mounts.append(
        {'Type': 'volume', 'Name': ANON_BRAINS_VOLUME, 'Destination': '/brains', 'RW': True}
    )
    networks = {
        'naota_default': {
            'Aliases': ['naota', cid[:12]],
            'IPAddress': '172.18.0.2',
            'EndpointID': 'e1',
            'NetworkID': 'n1',
            'MacAddress': '02:42:ac:12:00:02',
        },
        'naota-web': {
            'Aliases': ['naota'],
            'IPAddress': '172.19.0.3',
            'EndpointID': 'e2',
            'NetworkID': 'n2',
            'DriverOpts': {'x': 'y'},
        },
    }
    return {
        'Id': cid,
        'Name': '/naota',
        'Image': image,
        'State': {'Status': state},
        'Config': config,
        'HostConfig': host_config,
        'Mounts': mounts,
        'NetworkSettings': {'Networks': networks},
    }


class FakeDocker:
    """In-memory stand-in for the few Engine API calls the guard makes."""

    def __init__(self):
        self.containers = {}  # name -> inspect output
        self.images = {REF: NEW_IMAGE, OLD_IMAGE: OLD_IMAGE, NEW_IMAGE: NEW_IMAGE}
        self.calls = []
        self.create_status = None  # when set, the next POST /containers/create answers this
        self.created = 0

    def find(self, ref):
        for name, container in self.containers.items():
            if ref in (name, container['Id']):
                return name, container
        return None, None

    def __call__(self, method, path, body=None, timeout=60):
        self.calls.append((method, path, copy.deepcopy(body)))
        route, _, query = path.partition('?')
        segments = route.strip('/').split('/')
        if method == 'GET' and segments[0] == 'containers':
            return self._inspect_container(segments[1])
        if method == 'GET' and segments[0] == 'images':
            return self._inspect_image('/'.join(segments[1:-1]))
        if method == 'POST' and route == '/containers/create':
            return self._create(query.split('=', 1)[1], body)
        if method == 'POST' and segments[0] == 'containers' and segments[-1] == 'start':
            return self._start(segments[1])
        if method == 'DELETE' and segments[0] == 'containers':
            name, _ = self.find(segments[1])
            self.containers.pop(name, None)
            return 204, None
        if method == 'POST' and segments[0] == 'networks':
            return 200, None
        if method == 'POST' and route == '/images/create':
            self.images[REF] = NEW_IMAGE
            return 200, '{"status":"Downloaded newer image"}'
        return 500, {'message': 'unexpected call ' + method + ' ' + path}

    def _inspect_container(self, ref):
        _, container = self.find(ref)
        if not container:
            return 404, {'message': 'No such container'}
        return 200, copy.deepcopy(container)

    def _inspect_image(self, ref):
        if ref not in self.images:
            return 404, {'message': 'No such image'}
        image_id = self.images[ref]
        image_config = copy.deepcopy(IMAGE_CONFIG) if image_id == OLD_IMAGE else {}
        return 200, {'Id': image_id, 'Config': image_config}

    def _create(self, name, body):
        if self.create_status:
            forced, self.create_status = self.create_status, None
            return forced, {'message': 'forced'}
        if name in self.containers:
            return 409, {'message': 'Conflict. The container name is already in use'}
        if body['Image'] not in self.images:
            return 404, {'message': 'No such image: ' + body['Image']}
        self.created += 1
        cid = str(self.created) * 64
        container = naota_inspect(cid=cid, image=self.images[body['Image']], state='created')
        container['Config'] = {
            key: value
            for key, value in body.items()
            if key not in ('HostConfig', 'NetworkingConfig')
        }
        container['HostConfig'] = body['HostConfig']
        self.containers[name] = container
        return 201, {'Id': cid}

    def _start(self, ref):
        _, container = self.find(ref)
        if not container:
            return 404, {'message': 'No such container'}
        if container['State']['Status'] == 'running':
            return 304, None
        container['State']['Status'] = 'running'
        return 204, None

    def made(self, prefix):
        return [call for call in self.calls if call[0] == 'POST' and call[1].startswith(prefix)]

    def naota(self):
        return self.containers['naota']

    def set_state(self, state):
        self.containers['naota']['State']['Status'] = state


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def new_guard(docker):
    guard.api = docker
    clock = FakeClock()
    return guard.Guard(now=clock), clock


def reset_store():
    for entry in os.listdir(guard.STORE):
        os.unlink(os.path.join(guard.STORE, entry))


def fresh_scene(with_naota=True, tag_on=None):
    """Empty guard store, a fresh fake Docker (optionally with a running Naota) and a guard."""
    reset_store()
    docker = FakeDocker()
    if with_naota:
        docker.containers['naota'] = naota_inspect()
    if tag_on:
        docker.images[REF] = tag_on
    watcher, clock = new_guard(docker)
    return docker, watcher, clock


def spec_after(change):
    """create_spec of a deep copy of `snap` after `change(copy)` has edited it."""
    edited = copy.deepcopy(snap)
    change(edited['container'])
    return guard.create_spec(edited)


# ---------------- 1. The create body: the old image's own settings yield to the new image ----------------
snap = {
    'container': naota_inspect(cmd=['sh', '-c', 'NAOTA_DEPLOY_TARGET=hostinger exec uvicorn']),
    'image': IMAGE_CONFIG,
}
body, extra_networks = guard.create_spec(snap)
host_config = body['HostConfig']
check(
    "Env keeps what compose set and drops the old image's own values",
    body['Env'] == ['WATCHTOWER_TOKEN=naota-update', 'NAOTA_ADMIN_USER=admin'],
)
check(
    'a Cmd set by compose (Hostinger) is kept',
    body['Cmd'][2].startswith('NAOTA_DEPLOY_TARGET=hostinger'),
)
check(
    'Entrypoint, WorkingDir and User from the old image are cleared',
    body['Entrypoint'] is None and body['WorkingDir'] == '' and body['User'] == '',
)
check('a compose healthcheck is kept', body['Healthcheck']['Test'][3] == 'compose probe')
check(
    "the old image's labels go, compose and Traefik labels stay",
    'org.opencontainers.image.version' not in body['Labels']
    and body['Labels']['traefik.enable'] == 'true'
    and body['Labels']['com.docker.compose.project'] == 'naota',
)
check(
    'image VOLUME and EXPOSE entries are left to the new image',
    body['Volumes'] is None and body['ExposedPorts'] is None,
)
check('hostname named after the old container ID is cleared', body['Hostname'] == '')
check('no MAC address carried over', 'MacAddress' not in body)
check(
    'it is created from the image TAG (the version Watchtower pulled), not the old ID',
    body['Image'] == REF,
)
check(
    'port binding and restart policy carried over',
    host_config['PortBindings']['7777/tcp'][0]['HostPort'] == '7777'
    and host_config['RestartPolicy']['Name'] == 'unless-stopped',
)
check(
    'the anonymous /brains volume is reattached by name, so its data comes back',
    host_config['Binds'] == [ANON_BRAINS_VOLUME + ':/brains'],
)
check('named volumes are not added twice', len(host_config['Mounts']) == 3)
endpoints = body['NetworkingConfig']['EndpointsConfig']
check('created on the network compose named first', list(endpoints) == ['naota_default'])
check(
    'aliases keep the service name and drop the old container ID',
    endpoints['naota_default'] == {'Aliases': ['naota']},
)
check(
    'the second network (shared proxy) is connected after create',
    extra_networks == {'naota-web': {'Aliases': ['naota'], 'DriverOpts': {'x': 'y'}}},
)


def make_brains_read_only(container):
    container['Mounts'][3]['RW'] = False


def set_own_hostname(container):
    container['Config']['Hostname'] = 'my-naota'


def use_host_network(container):
    container['HostConfig']['NetworkMode'] = 'host'


check(
    'a read-only anonymous volume stays read-only',
    spec_after(make_brains_read_only)[0]['HostConfig']['Binds']
    == [ANON_BRAINS_VOLUME + ':/brains:ro'],
)
check(
    'a hostname the owner chose is kept',
    spec_after(set_own_hostname)[0]['Hostname'] == 'my-naota',
)
host_body, host_extra = spec_after(use_host_network)
check(
    'host network mode: no endpoint settings at all',
    'NetworkingConfig' not in host_body and host_extra == {},
)
imageless = guard.create_spec({'container': snap['container'], 'image': None})[0]
check(
    "without the old image's config nothing is dropped (safe fallback)",
    'NAOTA_PORT=7777' in imageless['Env'],
)
check(
    'create_spec leaves the snapshot itself untouched',
    snap['container']['Config']['Hostname'] == 'a' * 12
    and snap['container']['HostConfig']['Binds'] is None,
)

# ---------------- 2. The incident: an update removed Naota and never made the new one ----------------
docker, watcher, clock = fresh_scene(tag_on=OLD_IMAGE)
check('a running Naota is fine', watcher.check() == 'ok')
check(
    'its snapshot is saved to the guard volume',
    os.path.exists(os.path.join(guard.STORE, 'naota.json')),
)
docker.images[REF] = NEW_IMAGE  # Watchtower pulled the new version,
del docker.containers['naota']  # removed the old container, hit its deadline and gave up
check(
    'gone for less than the grace period: wait (Watchtower may still be creating it)',
    watcher.check() == 'waiting',
)
clock.t += 60
check(
    'still waiting at 60 s', watcher.check() == 'waiting' and not docker.made('/containers/create')
)
clock.t += 61
check('gone for 2 minutes: recreated', watcher.check() == 'recreated')
check('Naota runs again', docker.naota()['State']['Status'] == 'running')
check('on the NEW version Watchtower already pulled', docker.naota()['Image'] == NEW_IMAGE)
check(
    'under the same name',
    docker.made('/containers/create')[0][1] == '/containers/create?name=naota',
)
check(
    "compose's image label points at the new image (no needless recreate on the next `up`)",
    docker.naota()['Config']['Labels']['com.docker.compose.image'] == NEW_IMAGE,
)
check('joined the second network', len(docker.made('/networks/naota-web/connect')) == 1)
check(
    'the new container is watched from now on',
    watcher.check() == 'ok' and watcher.snap['container']['Id'] == FIRST_CREATED_ID,
)

# A second guard (the guard itself restarted) reads the snapshot back from its volume.
del docker.containers['naota']
restarted, restarted_clock = new_guard(docker)
restarted_clock.t += 1
restarted.check()
restarted_clock.t += 121
check(
    'a restarted guard still has the snapshot and recreates Naota',
    restarted.check() == 'recreated',
)

# ---------------- 3. Corner cases of recreating ----------------
docker, watcher, clock = fresh_scene()
watcher.check()
del docker.containers['naota']
del docker.images[REF]  # the tag is no longer on this machine
watcher.check()
clock.t += PAST_GRACE
check(
    'image missing: pulled, then created',
    watcher.check() == 'recreated' and docker.made('/images/create'),
)
check(
    'pull asks for the repository and the tag separately',
    docker.made('/images/create')[0][1]
    == '/images/create?fromImage=ghcr.io%2Fvuongtex%2Fnaota&tag=latest',
)

del docker.containers['naota']
watcher.check()
clock.t += PAST_GRACE
docker.create_status = 409  # Watchtower created it in that very second
check(
    'name taken meanwhile: leaves it to whoever made it, starts nothing',
    watcher.check() == 'failed',
)
check('the grace period starts over after an attempt', watcher.since is None)

docker, watcher, clock = fresh_scene(with_naota=False)
check('never saw Naota run, so no snapshot: does nothing', watcher.check() == 'no-snapshot')
clock.t += 500
check(
    '...even much later',
    watcher.check() == 'no-snapshot' and not docker.made('/containers/create'),
)

# ---------------- 4. Stopped by the owner (leave it) or by a broken update (start it) ----------------
docker, watcher, clock = fresh_scene(tag_on=OLD_IMAGE)
watcher.check()
docker.set_state('exited')  # the owner pressed Stop in Docker Manager
check(
    'stopped by the owner (tag still on its image): left alone',
    watcher.check() == 'owner-stopped',
)
clock.t += 3600
docker.images[REF] = NEW_IMAGE  # a newer image showing up later changes nothing
check(
    '...an hour later, with a newer image around, still left alone',
    watcher.check() == 'owner-stopped',
)
restarted, restarted_clock = new_guard(docker)
check('...and a restarted guard remembers it', restarted.check() == 'owner-stopped')
check('nothing was started', not docker.made('/containers/' + ORIGINAL_ID + '/start'))
docker.set_state('running')  # the owner starts it again
check(
    'running again: watched as usual',
    restarted.check() == 'ok' and not restarted.snap.get('owner_stopped'),
)

docker, watcher, clock = fresh_scene(tag_on=OLD_IMAGE)
watcher.check()
docker.images[REF] = NEW_IMAGE  # Watchtower pulled,
docker.set_state('exited')  # then the stop broke halfway and it gave up
check('stopped by an update: waits first', watcher.check() == 'waiting')
clock.t += PAST_GRACE
check(
    'then starts the old container again (old version comes back)',
    watcher.check() == 'started',
)
check(
    'the same container, no removal',
    docker.naota()['Id'] == ORIGINAL_ID and docker.naota()['State']['Status'] == 'running',
)

docker, watcher, clock = fresh_scene()
watcher.check()
docker.set_state('dead')  # a removal that failed halfway
watcher.check()
clock.t += PAST_GRACE
check(
    'dead: removed and created again',
    watcher.check() == 'recreated'
    and docker.naota()['Id'] == FIRST_CREATED_ID
    and docker.naota()['State']['Status'] == 'running',
)

docker, watcher, clock = fresh_scene()
watcher.check()
# Created but the start failed.
docker.containers['naota'] = naota_inspect(cid='b' * 64, image=NEW_IMAGE, state='created')
check('created but not started: waits first', watcher.check() == 'waiting')
clock.t += PAST_GRACE
check(
    'then starts it',
    watcher.check() == 'started' and docker.naota()['State']['Status'] == 'running',
)

for transient_state in ('restarting', 'removing', 'paused'):
    docker.set_state(transient_state)
    clock.t += 500
    check(f'{transient_state}: never touched', watcher.check() == 'ok')

# An ordinary update: the old container goes and the new one runs within seconds. The guard
# just follows along.
docker, watcher, clock = fresh_scene()
watcher.check()
docker.set_state('exited')
docker.images[REF] = NEW_IMAGE
watcher.check()
clock.t += 3
del docker.containers['naota']
watcher.check()
clock.t += 3
docker.containers['naota'] = naota_inspect(cid='c' * 64, image=NEW_IMAGE)
check(
    'normal update: the guard creates and starts nothing',
    watcher.check() == 'ok'
    and not docker.made('/containers/create')
    and not [call for call in docker.calls if call[1].endswith('/start')],
)
check('and watches the new container', watcher.snap['container']['Id'] == 'c' * 64)

# ---------------- 5. The real transport: HTTP over the Docker unix socket ----------------
socket_dir = tempfile.mkdtemp()
socket_path = os.path.join(socket_dir, 'docker.sock')
posted = []


class EngineHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        payload = json.dumps({'Id': 'x', 'State': {'Status': 'running'}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        posted.append((self.path, json.loads(self.rfile.read(length)) if length else None))
        self.send_response(204)
        self.end_headers()


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


engine = UnixServer(socket_path, EngineHandler)
threading.Thread(target=engine.serve_forever, daemon=True).start()
guard.api, guard.SOCKET = SOCKET_API, socket_path
status, answer = guard.api('GET', '/containers/naota/json')
check(
    'talks HTTP over the unix socket and decodes JSON',
    status == 200 and answer['State']['Status'] == 'running',
)
status, answer = guard.api('POST', '/containers/x/start', {'a': 1})
check(
    'POST sends a JSON body; an empty 204 answer decodes to None',
    status == 204 and answer is None and posted == [('/containers/x/start', {'a': 1})],
)
engine.shutdown()

# ---------------- 6. Shipped inside both compose files, as Hostinger receives them ----------------
guard_source = (ROOT / 'docker' / 'guard.py').read_text(encoding='utf-8')
check("guard.py has no '$' (compose would read it as a variable)", '$' not in guard_source)
sync_run = subprocess.run(
    [sys.executable, str(ROOT / 'tools' / 'sync_guard.py'), '--check'],
    capture_output=True,
    text=True,
)
check(
    'both compose files carry the current guard.py (else: python tools/sync_guard.py)',
    sync_run.returncode == 0,
)

# The compose files embed a compact copy (hPanel rejects a compose file over 32,768 characters,
# owner report 2026-11-14). It has to be the very same program: an identical syntax tree once
# the docstrings are removed.
sync_guard = load_module('sync_guard', ROOT / 'tools' / 'sync_guard.py')
compact = sync_guard.compact(guard_source)


def tree_without_docstrings(code):
    tree = ast.parse(code)
    scopes = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    for node in ast.walk(tree):
        if not (isinstance(node, scopes) and node.body):
            continue
        first = node.body[0]
        is_docstring = (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        )
        if is_docstring:
            node.body = node.body[1:]
    return ast.dump(tree)


check(
    'the compact copy is the same program as guard.py',
    tree_without_docstrings(guard_source) == ast.dump(ast.parse(compact)),
)
compact_tokens = list(tokenize.generate_tokens(io.StringIO(compact).readline))
check(
    'the compact copy drops docstrings, comments and blank lines',
    '"""' not in compact
    and '\n\n' not in compact
    and not any(token.type == tokenize.COMMENT for token in compact_tokens),
)
check('the compact copy is much smaller than guard.py', len(compact) < len(guard_source) * 0.8)
check("the compact copy has no '$' either", '$' not in compact)
check(
    "compact() keeps a '#' inside a string and cuts a real comment",
    sync_guard.compact('x = "a#b"  # note\nif x:\n    y = 1\n') == 'x = "a#b"\nif x:\n  y = 1\n',
)
for compose_name in ('docker-compose.yml', 'docker-compose.hostinger.yml'):
    services = yaml.safe_load((ROOT / compose_name).read_text(encoding='utf-8'))['services']
    guard_service = services.get('guard') or {}
    guard_volumes = guard_service.get('volumes', [])
    check(f'{compose_name}: has the guard service', bool(guard_service))
    check(
        f'{compose_name}: guard runs the compact copy of guard.py',
        guard_service.get('command') == [compact]
        and guard_service.get('entrypoint') == ['python', '-u', '-c'],
    )
    check(
        f'{compose_name}: guard has no network at all', guard_service.get('network_mode') == 'none'
    )
    check(
        f'{compose_name}: guard reaches the Docker socket and keeps its snapshot on a volume',
        '/var/run/docker.sock:/var/run/docker.sock' in guard_volumes
        and 'guard-data:/guard' in guard_volumes,
    )
    check(
        f"{compose_name}: guard watches THIS stack's Naota",
        guard_service.get('environment', {}).get('NAOTA_NAME') == '${NAOTA_NAME:-naota}'
        and guard_service.get('container_name') == '${NAOTA_NAME:-naota}-guard',
    )
    check(
        f'{compose_name}: guard comes back after a reboot',
        guard_service.get('restart') == 'unless-stopped',
    )
    check(
        f'{compose_name}: guard is stopped before Naota on `down`',
        guard_service.get('depends_on') == ['naota'],
    )
    # Watchtower must never update the guard: it watches the Naota container by exact name only.
    check(
        f'{compose_name}: Watchtower watches Naota only',
        str(services['watchtower']['command']).strip() == '${NAOTA_NAME:-naota}',
    )
    watchtower_env = services['watchtower']['environment']
    check(
        f"{compose_name}: an update from the button gets 30 minutes, not Watchtower's 10",
        watchtower_env.get('WATCHTOWER_HTTP_API_UPDATE_TIMEOUT') == '30m',
    )

if FAIL:
    print('\nFAILED:', ', '.join(FAIL))
    sys.exit(1)
print('\nOK - test_update_guard: all passed')
