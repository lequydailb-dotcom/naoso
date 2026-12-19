"""Update guard for Naota: puts the Naota container back when an update leaves it missing or stopped.

Why it is needed: Watchtower swaps a container in three steps (stop, remove, create the new one),
and if the stop or the removal reports an error it simply gives up before the create. The update
button allows Watchtower 10 minutes for the pull AND the removal; on a VPS with a slow disk,
deleting the old container can take longer than that, even though Docker quietly completes the
removal a little later. The result is no Naota at all: the domain returns 404 until someone
presses Redeploy (owner report 2026-11-13).

What it does: the guard runs next to Watchtower on the same Docker socket. While Naota is running
it keeps a copy of how that container was created, and it only steps in for the states a broken
update leaves behind:
  - missing for GRACE seconds: build it again from that copy (on whatever image its tag names
    now, i.e. the new version Watchtower already pulled) and start it;
  - stopped while its tag already names a newer image (Watchtower pulled, then the stop or the
    removal failed): start it again, which brings the old version back;
  - dead (a removal that broke halfway): remove it and build it again;
  - created by someone else but still not started after GRACE seconds: start it.
A container the owner stops by hand still has its tag on its own image, so it is left alone.

Constraints: standard library only and no network (the compose service runs it with network_mode
none). The compose files embed this file inline, where a dollar sign would be read as a variable,
so the code never uses one. Keep docker-compose.yml and docker-compose.hostinger.yml in step by
running: python tools/sync_guard.py"""

import http.client
import json
import os
import signal
import socket
import sys
import time
import urllib.parse
from contextlib import suppress


def _setting(key, fallback):
    return os.environ.get(key) or fallback


NAME = _setting('NAOTA_NAME', 'naota')
SOCKET = _setting('NAOTA_GUARD_SOCKET', '/var/run/docker.sock')
STORE = _setting('NAOTA_GUARD_DIR', '/guard')
EVERY = float(_setting('NAOTA_GUARD_EVERY', 15))
GRACE = float(_setting('NAOTA_GUARD_GRACE', 120))

# Container states in which Naota is alive or on its way, so the guard has nothing to do.
_ALIVE = ('running', 'restarting', 'paused', 'removing')
# Config keys whose value is dropped when it only came from the old image, with their empty value.
_IMAGE_DEFAULTS = (
    ('WorkingDir', ''),
    ('User', ''),
    ('Cmd', None),
    ('Entrypoint', None),
    ('Healthcheck', None),
    ('StopSignal', ''),
)
_COMPOSE_IMAGE_LABEL = 'com.docker.compose.image'


def log(msg: str) -> None:
    stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    print(stamp, '[guard]', msg, flush=True)


class DockerConnection(http.client.HTTPConnection):
    """HTTP spoken over the Docker unix socket instead of TCP."""

    def __init__(self, timeout: float) -> None:
        super().__init__('localhost', timeout=timeout)

    def connect(self) -> None:
        unix = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        unix.settimeout(self.timeout)
        unix.connect(SOCKET)
        self.sock = unix


def api(method: str, path: str, body=None, timeout: float = 60) -> tuple:
    """One Docker Engine API call: (status, parsed JSON, else the raw text, else None)."""
    payload = json.dumps(body).encode() if body is not None else None
    headers = {'Content-Type': 'application/json'} if payload else {}
    link = DockerConnection(timeout)
    try:
        link.request(method, path, body=payload, headers=headers)
        reply = link.getresponse()
        content = reply.read()
    finally:
        link.close()
    if not content:
        return reply.status, None
    with suppress(ValueError):
        return reply.status, json.loads(content)
    return reply.status, content.decode('utf-8', 'replace')


def quote(value: str) -> str:
    """Escape a query value. Paths carry names and image refs unescaped, as the docker CLI does."""
    return urllib.parse.quote(value, safe='')


def tag_image_id(ref: str):
    """The image ID this tag names right now, or None when the tag is not on this machine."""
    status, found = api('GET', '/images/' + ref + '/json')
    usable = status == 200 and isinstance(found, dict)
    return found.get('Id') if usable else None


def endpoint(ep: dict, cid: str, network: str) -> dict:
    """The parts of an endpoint worth copying to a new container; runtime-only fields are left out."""
    kept = {}
    own_names = (cid, cid[:12])
    aliases = [alias for alias in ep.get('Aliases') or [] if alias not in own_names]
    if network != 'bridge' and aliases:
        kept['Aliases'] = aliases
    for field in ('IPAMConfig', 'Links', 'DriverOpts'):
        value = ep.get(field)
        if value:
            kept[field] = value
    return kept


def _copy(value):
    return json.loads(json.dumps(value))


def _strip_image_values(config, image):
    """Drop what the container only had because the old image set it, so the new image's own
    defaults apply, exactly as after a normal update."""
    for field, blank in _IMAGE_DEFAULTS:
        if field in config and config.get(field) == image.get(field):
            config[field] = blank
    inherited_env = image.get('Env') or []
    config['Env'] = [line for line in config.get('Env') or [] if line not in inherited_env]
    image_labels = image.get('Labels') or {}
    labels = config.get('Labels') or {}
    config['Labels'] = {key: val for key, val in labels.items() if image_labels.get(key) != val}
    for field in ('Volumes', 'ExposedPorts'):
        from_image = image.get(field) or {}
        own = {key: val for key, val in (config.get(field) or {}).items() if key not in from_image}
        config[field] = own or None


def _name_anonymous_volumes(container, host):
    """Anonymous volumes appear only in the inspect's Mounts. Bind them by name so their data
    comes back with the new container."""
    covered = {mount.get('Target') for mount in host.get('Mounts') or []}
    covered.update(bind.split(':')[1] for bind in host.get('Binds') or [] if ':' in bind)
    for mount in container.get('Mounts') or []:
        is_volume = mount.get('Type') == 'volume' and mount.get('Name')
        if not is_volume or mount.get('Destination') in covered:
            continue
        suffix = '' if mount.get('RW', True) else ':ro'
        entry = mount['Name'] + ':' + mount['Destination'] + suffix
        host['Binds'] = (host.get('Binds') or []) + [entry]


def create_spec(snap: dict) -> tuple:
    """From a saved inspect, build (create body, extra networks to connect), the way Watchtower
    builds one."""
    container = snap['container']
    image = snap.get('image') or {}
    cid = container['Id']
    config = _copy(container['Config'])
    host = _copy(container['HostConfig'])
    _strip_image_values(config, image)
    if config.get('Hostname') == cid[:12]:
        config['Hostname'] = ''
    config.pop('MacAddress', None)
    _name_anonymous_volumes(container, host)
    attached = (container.get('NetworkSettings') or {}).get('Networks') or {}
    mode = host.get('NetworkMode') or ''
    config['HostConfig'] = host
    shared_stack = mode in ('host', 'none') or mode.startswith('container:')
    if shared_stack or not attached:
        return config, {}
    primary = mode if mode in attached else next(iter(attached))
    settings = endpoint(attached[primary], cid, primary)
    config['NetworkingConfig'] = {'EndpointsConfig': {primary: settings}}
    others = {net: endpoint(ep, cid, net) for net, ep in attached.items() if net != primary}
    return config, others


def pull(ref: str) -> None:
    repository, _, tag = ref.rpartition(':')
    if '@' in ref or '/' in tag or not repository:
        repository, tag = ref, ''
    query = 'fromImage=' + quote(repository)
    if tag:
        query += '&tag=' + quote(tag)
    status, _ = api('POST', '/images/create?' + query, timeout=1800)
    log('pull ' + ref + ': HTTP ' + str(status))


def create(snap: dict, body: dict) -> tuple:
    """POST /containers/create. Compose records the image ID in a label; like Watchtower, point it
    at the image the tag names now, so the next `docker compose up` does not recreate it needlessly."""
    current = tag_image_id(body.get('Image') or '')
    labels = body['Labels']
    if current and labels.get(_COMPOSE_IMAGE_LABEL) == snap['container'].get('Image'):
        labels[_COMPOSE_IMAGE_LABEL] = current
    return api('POST', '/containers/create?name=' + quote(NAME), body, timeout=300)


def recreate(snap: dict) -> bool:
    """Build and start the container from the snapshot. True once it is running again."""
    body, networks = create_spec(snap)
    status, reply = create(snap, body)
    if status == 404:
        # The image is no longer on this machine: fetch it and try one more time.
        pull(body.get('Image') or '')
        status, reply = create(snap, body)
    if status == 201:
        made = reply['Id']
        for net, settings in networks.items():
            request = {'Container': made, 'EndpointConfig': settings}
            code, answer = api('POST', '/networks/' + net + '/connect', request)
            if code != 200:
                log('connect to network ' + net + ' failed: HTTP ' + str(code) + ' ' + str(answer))
        return start(made)
    if status == 409:
        taken = ' is taken again (Watchtower may have made it meanwhile): leaving it'
        log('the name ' + NAME + taken)
    else:
        log('create failed: HTTP ' + str(status) + ' ' + str(reply))
    return False


def start(ref: str) -> bool:
    status, reply = api('POST', '/containers/' + ref + '/start', timeout=300)
    started = status in (204, 304)
    if started:
        log('started ' + NAME)
    else:
        log('start failed: HTTP ' + str(status) + ' ' + str(reply))
    return started


def snapshot_path() -> str:
    return os.path.join(STORE, NAME + '.json')


def load_snapshot() -> dict | None:
    stored = None
    with suppress(ValueError, OSError), open(snapshot_path(), encoding='utf-8') as handle:
        stored = json.load(handle)
    return stored


def save_snapshot(snap: dict) -> None:
    target = snapshot_path()
    staging = target + '.tmp'
    try:
        os.makedirs(STORE, exist_ok=True)
        with open(staging, 'w', encoding='utf-8') as handle:
            json.dump(snap, handle)
        os.replace(staging, target)
    except OSError as problem:
        log('could not save the snapshot (kept in memory only): ' + str(problem))


class Guard:
    def __init__(self, now=time.monotonic) -> None:
        # `since`: when the problem being watched was first noticed, or None.
        self.now, self.since = now, None
        # Shape: {"container": inspect, "image": its image's Config, "owner_stopped": ID}.
        self.snap = load_snapshot()

    def _saved(self):
        return self.snap or {}

    def _saved_id(self):
        return self._saved().get('container', {}).get('Id')

    def _remember(self, container):
        status, image = api('GET', '/images/' + container['Image'] + '/json')
        config = (image or {}).get('Config') if status == 200 else None
        self.snap = fresh = {'container': container, 'image': config}
        save_snapshot(fresh)
        log('watching ' + NAME + ' (' + container['Id'][:12] + ')')

    def check(self) -> str:
        status, container = api('GET', '/containers/' + NAME + '/json')
        if status == 404:
            return self.missing()
        if status != 200 or not isinstance(container, dict):
            return 'unknown'
        state = (container.get('State') or {}).get('Status') or ''
        if state not in _ALIVE:
            return self.not_running(container, state)
        self.since = None
        changed = self._saved_id() != container['Id'] or self._saved().get('owner_stopped')
        if state == 'running' and changed:
            self._remember(container)
        return 'ok'

    def waited(self) -> bool:
        """True once the same problem has gone on for GRACE seconds."""
        moment = self.now()
        if self.since is None:
            self.since = moment
        return moment - self.since >= GRACE

    def _act(self, label, action, target):
        """Reset the wait, then run the repair; `label` on success, 'failed' otherwise."""
        self.since = None
        return label if action(target) else 'failed'

    def missing(self) -> str:
        if not self.snap:
            return 'no-snapshot'
        if self.waited():
            gone = ' has been gone for ' + str(int(GRACE)) + 's'
            log(NAME + gone + ' (an update stopped halfway?): creating it again')
            return self._act('recreated', recreate, self.snap)
        return 'waiting'

    def not_running(self, c: dict, state: str) -> str:
        cid = c['Id']
        if cid == self._saved().get('owner_stopped'):
            return 'owner-stopped'
        known = self._saved_id()
        if state == 'dead':
            if not (self.snap and self.waited()):
                return 'waiting'
            log(NAME + ' is dead (a removal broke halfway): removing it and creating it again')
            api('DELETE', '/containers/' + cid + '?force=1', timeout=300)
            return self._act('recreated', recreate, self.snap)
        if state == 'exited' and cid == known:
            tag = (c.get('Config') or {}).get('Image') or ''
            if self.since is None and tag_image_id(tag) == c.get('Image'):
                # Saved to disk, so a guard that restarts also leaves it alone.
                self.snap['owner_stopped'] = cid
                save_snapshot(self.snap)
                return 'owner-stopped'
            news = ' was stopped by an update that never finished: starting it again'
        elif state == 'created' and cid != known:
            news = ' was created but never started: starting it'
        else:
            return 'left-alone'
        if not self.waited():
            return 'waiting'
        log(NAME + news)
        return self._act('started', start, cid)


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    every, grace = str(int(EVERY)), str(int(GRACE))
    log('guarding container ' + NAME + ' (checks every ' + every + 's, acts after ' + grace + 's)')
    watcher = Guard()
    while True:
        try:
            watcher.check()
        except Exception as problem:
            # The Docker socket may be busy or gone for a moment: the next round tries again.
            log('check failed: ' + type(problem).__name__ + ': ' + str(problem))
        time.sleep(EVERY)


if __name__ == '__main__':
    main()
