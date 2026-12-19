"""Open Naota to the outside world without a VPS: a tunnel Naota starts and looks after by itself.

Why this exists: a person running Naota on a home Windows or Mac machine has no public IP and no open ports, so the
Caddy flow in routes/domain.py (which needs 80/443 reachable) is useless to them. A tunnel turns the connection
around: the local `cloudflared` calls out to Cloudflare, and Cloudflare sends visitors back through that link. The
owner only fills in a form in Settings.

The Settings form offers three modes:
- quick: `cloudflared tunnel --url` and Cloudflare hands back a random https://<words>.trycloudflare.com. Needs no
  account or domain; the address is new after every restart.
- token: a named tunnel the owner made in Cloudflare Zero Trust. They paste the token, or the whole install command
  Cloudflare displays (the token is fished out of it), and the hostname configured there never changes.
- tailscale: the owner installs Tailscale and signs in on their own; Naota then asks the local tailscaled to proxy
  https://<machine>.<tailnet>.ts.net to this server (`tailscale serve`). Only the owner's tailnet devices can reach
  it, so the Internet at large sees nothing.

For cloudflared, Naota fetches the build matching the OS and CPU (Windows x64/ARM, macOS Intel/Apple Silicon, Linux)
the first time it is needed, stores it under <state>/bin, starts it alongside the server and restarts it after a drop.

The dashboard behind the tunnel can run shell commands, hence these guards:
- No admin password, no tunnel. If the password vanishes later (reset-auth), the supervisor tears the tunnel down
  within seconds; otherwise a stranger opening the link would land on "create account".
- While the tunnel is on, config.require_login() returns True, so the dashboard cannot disable login.
- The token is encrypted at rest (config._SECRET_PATHS) and passed to cloudflared in the TUNNEL_TOKEN environment
  variable, never on the command line where any process listing would show it.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from collections import deque
from pathlib import Path

import config as cfgmod
import localefmt
import winproc

SETTINGS_KEY = 'remote_tunnel'
MODES = ('quick', 'token', 'tailscale')
DEFAULT_MODE = 'quick'
DOWNLOAD_ROOT = 'https://github.com/cloudflare/cloudflared/releases/latest/download/'

TRYCLOUDFLARE_LINK = re.compile(r'https://[a-z0-9-]+\.trycloudflare\.com', re.I)
# Tunnel tokens are base64-encoded JSON ({"a": account, "t": tunnel id, "s": secret}), hence the fixed "eyJ" prefix.
TOKEN_CANDIDATE = re.compile(r'eyJ[A-Za-z0-9+/_=-]{40,}')
CONNECTED_LOG_TEXT = ('Registered tunnel connection', 'Connection registered')

# Pause before relaunching cloudflared after it exits, growing with each failure in a row. A run that stayed up for
# more than HEALTHY_RUN_SECONDS resets the streak.
RESTART_DELAYS = (3, 10, 30, 60)
HEALTHY_RUN_SECONDS = 120
PASSWORD_CHECK_EVERY = 5

# The Linux/Windows/macOS release asset per normalised CPU name.
_ASSETS = {
    'windows': {
        'amd64': 'cloudflared-windows-amd64.exe',
        'arm64': 'cloudflared-windows-arm64.exe',
        '386': 'cloudflared-windows-386.exe',
    },
    'darwin': {
        'amd64': 'cloudflared-darwin-amd64.tgz',
        'arm64': 'cloudflared-darwin-arm64.tgz',
    },
    'linux': {
        'amd64': 'cloudflared-linux-amd64',
        'arm64': 'cloudflared-linux-arm64',
        'arm': 'cloudflared-linux-arm',
    },
}
_MIN_BINARY_BYTES = (
    5 * 1024 * 1024
)  # real builds are 30+ MB; anything this small is an HTML error page
_LOOPBACK_NAMES = ('localhost', '127.0.0.1', '::1', '0.0.0.0')


def section(cfg=None) -> dict:
    """The remote_tunnel part of the settings; an empty dict when missing or unreadable."""
    if cfg is None:
        try:
            cfg = cfgmod.read_settings()
        except Exception:
            return {}
    block = cfg.get(SETTINGS_KEY)
    if isinstance(block, dict):
        return block
    return {}


def enabled(cfg=None) -> bool:
    return bool(section(cfg).get('enabled'))


def _mode_of(settings: dict) -> str:
    chosen = settings.get('mode')
    return chosen if chosen in MODES else DEFAULT_MODE


# ---- tokens


def _decode_token(text: str, decoder):
    padded = text + '=' * (-len(text) % 4)
    try:
        return json.loads(decoder(padded).decode('utf-8'))
    except Exception:
        return None


def token_info(token: str):
    """Account and tunnel id from a Cloudflare tunnel token, or None when the text is not one."""
    candidate = (token or '').strip()
    if not candidate:
        return None
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        payload = _decode_token(candidate, decoder)
        if not isinstance(payload, dict):
            continue
        if all(payload.get(field) for field in ('a', 't', 's')):
            return {'account': str(payload['a']), 'tunnel_id': str(payload['t'])}
    return None


def extract_token(text: str) -> str:
    """Pull the tunnel token out of whatever was pasted, or "" when there is none.

    The Cloudflare page for a new connector shows a full command, and owners usually copy all of it, e.g.
    `cloudflared.exe service install eyJ...`, `sudo cloudflared service install eyJ...`, a `brew install ... &&`
    chain, `cloudflared tunnel run --token eyJ...` or a `docker run` line. A bare token works just as well.
    """
    for found in TOKEN_CANDIDATE.finditer(text or ''):
        if token_info(found.group(0)):
            return found.group(0)
    return ''


# ---- the cloudflared program


def _normalise_cpu(machine: str) -> str:
    if machine in ('arm64', 'aarch64', 'armv8', 'armv8l'):
        return 'arm64'
    if machine in ('x86_64', 'amd64', 'x64'):
        return 'amd64'
    if machine in ('i386', 'i686', 'x86'):
        return '386'
    if machine.startswith('arm'):
        return 'arm'
    return ''


def asset_name(system: str = '', machine: str = '') -> str:
    """Name of the cloudflared release file for this OS and CPU; "" when Cloudflare ships none."""
    os_name = (system or platform.system()).lower()
    cpu = _normalise_cpu((machine or platform.machine()).lower())
    return _ASSETS.get(os_name, {}).get(cpu, '')


def bin_dir() -> Path:
    return Path(cfgmod.STATE_DIR) / 'bin'


def local_binary() -> Path:
    exe = 'cloudflared.exe' if os.name == 'nt' else 'cloudflared'
    return bin_dir() / exe


def find_binary() -> str:
    """Prefer the copy Naota fetched itself (known good), else one the owner installed via brew, winget or apt."""
    ours = local_binary()
    if ours.is_file():
        return str(ours)
    return shutil.which('cloudflared') or ''


def _cloudflared_version(path: str) -> str:
    try:
        done = subprocess.run(
            [path, '--version'],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=winproc.no_window(),
        )
        printed = (done.stdout or '') + (done.stderr or '')
    except Exception:
        return ''
    if 'cloudflared' not in printed.lower():
        return ''
    return printed.strip().splitlines()[0]


def _unpack_from_tgz(archive: Path, target: Path, asset: str) -> None:
    with tarfile.open(archive) as bundle:
        wanted = None
        for entry in bundle.getmembers():
            if entry.isfile() and Path(entry.name).name == 'cloudflared':
                wanted = entry
                break
        if wanted is None:
            raise RuntimeError('cloudflared missing from ' + asset)
        target.write_bytes(bundle.extractfile(wanted).read())


def _discard(*paths: Path) -> None:
    for leftover in paths:
        with contextlib.suppress(OSError):
            leftover.unlink()


def install_binary() -> str:
    """Fetch cloudflared into <state>/bin and return where it landed; RuntimeError carries a readable reason.

    Uses httpx, not urllib: python.org's macOS build has no system CA store until the owner runs
    "Install Certificates.command", so urllib's TLS fails there, whereas httpx brings certifi along.
    """
    asset = asset_name()
    if not asset:
        machine = f'{platform.system()} {platform.machine()}'
        raise RuntimeError(
            localefmt.chu(
                f'Cloudflare chưa có bản cloudflared cho máy này ({machine}).',
                f'Cloudflare publishes no cloudflared build for this machine ({machine}).',
            )
        )
    import httpx

    final_path = local_binary()
    final_path.parent.mkdir(parents=True, exist_ok=True)
    download_path = final_path.with_name(final_path.name + '.part')
    staged_path = final_path.with_name(final_path.name + '.new')
    try:
        with httpx.stream('GET', DOWNLOAD_ROOT + asset, follow_redirects=True, timeout=60) as resp:
            resp.raise_for_status()
            with open(download_path, 'wb') as sink:
                for block in resp.iter_bytes(1 << 16):
                    sink.write(block)
        if asset.endswith('.tgz'):
            _unpack_from_tgz(download_path, staged_path, asset)
        else:
            os.replace(download_path, staged_path)
        if staged_path.stat().st_size < _MIN_BINARY_BYTES:
            raise RuntimeError('download too small')
        os.chmod(staged_path, 0o755)
        if not _cloudflared_version(str(staged_path)):
            raise RuntimeError('downloaded file does not run')
        os.replace(staged_path, final_path)
    except Exception as exc:
        raise RuntimeError(
            localefmt.chu(
                f'Không tải được cloudflared: {exc}', f'Could not download cloudflared: {exc}'
            )
        ) from exc
    finally:
        _discard(download_path, staged_path)
    return str(final_path)


# ---- where visitors go, and reading cloudflared's log


def local_port() -> int:
    try:
        return int(os.getenv('NAOTA_PORT', '7777'))
    except ValueError:
        return 7777


def local_target() -> str:
    """The URL cloudflared forwards to: this server, on an address it really listens on."""
    host = (os.getenv('NAOTA_HOST', '127.0.0.1') or '').strip()
    if host in ('', '0.0.0.0', '::', '[::]', 'localhost'):
        host = '127.0.0.1'
    elif ':' in host and not host.startswith('['):
        host = f'[{host}]'
    return f'http://{host}:{local_port()}'


def parse_quick_url(line: str) -> str:
    found = TRYCLOUDFLARE_LINK.search(line or '')
    if not found:
        return ''
    link = found.group(0)
    # cloudflared requests its address from api.trycloudflare.com; that host is never the answer.
    if link.lower().startswith('https://api.'):
        return ''
    return link


_JSON_OBJECT = re.compile(r'\{[^{}]*\}')
_HOSTNAME_FIELD = re.compile(r'"hostname"\s*:\s*"([^"]+)"')
_SERVICE_FIELD = re.compile(r'"service"\s*:\s*"([^"]+)"')


def parse_ingress(line: str):
    """List of (hostname, service) from a token tunnel's "Updated to new configuration" line, else None.

    cloudflared prints the ingress rules set in the Cloudflare dashboard as escaped JSON, for example
    config="{\\"ingress\\":[{\\"hostname\\":\\"naota.example.com\\", \\"service\\":\\"http://localhost:7777\\"}, ...]}".
    Reading them lets Settings show the live address without making the owner type it again.
    """
    if 'Updated to new configuration' not in (line or ''):
        return None
    unescaped = line.replace('\\"', '"')
    pairs = []
    for block in _JSON_OBJECT.finditer(unescaped):
        body = block.group(0)
        host = _HOSTNAME_FIELD.search(body)
        if not host:
            continue
        service = _SERVICE_FIELD.search(body)
        pairs.append((host.group(1).strip().lower(), service.group(1).strip() if service else ''))
    return pairs


_SERVICE_URL = re.compile(r'^https?://(\[[^\]]+\]|[^/:]+)(?::(\d+))?')


def service_points_here(service: str) -> bool:
    """True when an ingress service (say http://localhost:7777) lands on this Naota."""
    parsed = _SERVICE_URL.match((service or '').strip().lower())
    if not parsed:
        return False
    host = parsed.group(1).strip('[]')
    if host not in _LOOPBACK_NAMES:
        bound = (os.getenv('NAOTA_HOST', '') or '').strip().strip('[]').lower()
        if host != bound:
            return False
    port = int(parsed.group(2)) if parsed.group(2) else 80
    return port == local_port()


# ---- a cloudflared orphaned by an earlier Naota


def _pid_path() -> Path:
    return Path(cfgmod.STATE_DIR) / 'remote-tunnel.pid'


def _quiet_run(command, timeout):
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=winproc.no_window(),
    )


def _is_cloudflared_process(pid: int) -> bool:
    try:
        if os.name == 'nt':
            listing = _quiet_run(['tasklist', '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'], 10)
            return 'cloudflared' in (listing.stdout or '').lower()
        cmdline = Path(f'/proc/{pid}/cmdline')
        if cmdline.exists():
            text = cmdline.read_bytes().decode('utf-8', 'replace')
        else:
            text = _quiet_run(['ps', '-p', str(pid), '-o', 'command='], 10).stdout or ''
        return 'cloudflared' in text.lower()
    except Exception:
        return False


def _terminate_pid(pid: int) -> bool:
    if os.name == 'nt':
        return winproc.kill_tree(pid)
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
        return True
    return False


def kill_stray() -> bool:
    """Stop a cloudflared left running by a previous Naota (after a crash or a Task Manager kill).

    Children outlive their parent on every OS. Without this cleanup a restart ends up with two connectors: an old
    quick tunnel keeping a dead link alive, or an old named connector still holding a token the owner replaced.
    """
    marker = _pid_path()
    try:
        pid = int(marker.read_text().strip())
    except (OSError, ValueError):
        return False
    stopped = False
    if 0 < pid != os.getpid() and _is_cloudflared_process(pid):
        stopped = _terminate_pid(pid)
    _discard(marker)
    return stopped


# ---- Tailscale
# Tailscale needs a system service plus an account login, so Naota never installs it; it only drives the CLI of the
# owner's own install. `tailscale serve --bg` stores the proxy inside tailscaled, which keeps it alive across Naota
# restarts: there is no child process to babysit, just a setting to turn on and off.

TS_SERVE_TIMEOUT = 25
TS_STATUS_TTL = 10.0
# How often to try again while Tailscale is absent, signed out, or waiting for HTTPS to be switched on.
TS_RETRY_EVERY = 15
_TS_ENABLE_LINK = re.compile(r'https://login\.tailscale\.com/\S+')
_TS_SITE_LINK = re.compile(r'https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net', re.I)
_TS_HEALTH_EVERY = 30


def _tailscale_install_paths():
    """Places the official installers drop the CLI when PATH does not have it."""
    if os.name == 'nt':
        program_files = os.environ.get('ProgramFiles', r'C:\Program Files')
        return [os.path.join(program_files, 'Tailscale', 'tailscale.exe')]
    if sys.platform != 'darwin':
        return []
    # The App Store and standalone Mac apps use the app executable itself as the CLI.
    return [
        '/Applications/Tailscale.app/Contents/MacOS/Tailscale',
        '/opt/homebrew/bin/tailscale',
        '/usr/local/bin/tailscale',
    ]


def find_tailscale() -> str:
    on_path = shutil.which('tailscale')
    if on_path:
        return on_path
    return next((p for p in _tailscale_install_paths() if os.path.isfile(p)), '')


def _tailscale_env() -> dict:
    """Environment given to every `tailscale` command.

    The macOS standalone app executable behaves as the CLI only from a terminal or when TAILSCALE_BE_CLI=1. Started by
    launchd (Naota's LaunchAgent) without it, it tries to launch the GUI, prints "The Tailscale GUI failed to start"
    and no JSON, and Settings wrongly reported "not signed in". Other tailscale builds simply ignore the variable.
    """
    cli_env = os.environ.copy()
    cli_env['TAILSCALE_BE_CLI'] = '1'
    return cli_env


def _as_text(chunk) -> str:
    if isinstance(chunk, bytes):
        return chunk.decode('utf-8', 'replace')
    return chunk or ''


def _tailscale(binary: str, args, timeout: float = 15):
    """Run the CLI; returns (exit code, combined output), with exit code None if it hit `timeout`."""
    try:
        done = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env=_tailscale_env(),
            creationflags=winproc.no_window(),
        )
    except subprocess.TimeoutExpired as late:
        # What was captured before the timeout comes back as bytes regardless of text=True.
        return None, _as_text(late.stdout) + _as_text(late.stderr)
    except Exception as exc:
        return -1, str(exc)
    return done.returncode, (done.stdout or '') + (done.stderr or '')


def tailscale_info(binary: str = None) -> dict:
    """Installed flag, backend state (Running, NeedsLogin, Stopped...), DNS name and IP, via `tailscale status --json`."""
    if binary is None:
        binary = find_tailscale()
    info = {'installed': bool(binary), 'backend': '', 'dns_name': '', 'ip': ''}
    if not binary:
        return info
    _, printed = _tailscale(binary, ['status', '--json'], timeout=10)
    try:
        status = json.loads(printed[printed.index('{') :])
    except ValueError:
        # tailscaled is not running: "failed to connect to local tailscaled", no JSON at all.
        info['backend'] = 'Stopped'
        return info
    node = status.get('Self') or {}
    addresses = node.get('TailscaleIPs') or []
    info['backend'] = str(status.get('BackendState') or '')
    info['dns_name'] = str(node.get('DNSName') or '').rstrip('.').lower()
    info['ip'] = str(addresses[0]) if addresses else ''
    return info


def tailscale_serve_on(binary: str, target: str) -> dict:
    """Have tailscaled proxy https://<machine>.ts.net to `target`.

    On a tailnet that never used HTTPS certificates, the command prints a login.tailscale.com link and blocks until
    the owner clicks Enable there. The link is returned so Settings can show it and we retry later, rather than
    leaving a request hanging.
    """
    code, printed = _tailscale(
        binary, ['serve', '--bg', '--https=443', target], timeout=TS_SERVE_TIMEOUT
    )
    enable_link = _TS_ENABLE_LINK.search(printed)
    site_link = _TS_SITE_LINK.search(printed)
    return {
        'ok': code == 0,
        'url': site_link.group(0).lower() if site_link else '',
        'enable_url': enable_link.group(0).rstrip('.,)') if enable_link else '',
        'output': printed.strip(),
    }


def tailscale_serve_off(binary: str) -> bool:
    """Drop only Naota's :443 handler; `serve reset` would also wipe the owner's other serve and funnel entries."""
    code, _ = _tailscale(binary, ['serve', '--https=443', 'off'], timeout=15)
    return code == 0


# ---- texts shown in Settings


def _msg_need_password():
    return localefmt.chu(
        'Cần đặt mật khẩu đăng nhập trước khi mở Naota ra Internet.',
        'Set a login password before opening Naota to the Internet.',
    )


def _msg_bad_token():
    return localefmt.chu('Chưa có token Cloudflare hợp lệ.', 'No valid Cloudflare token saved.')


def _msg_token_rejected():
    return localefmt.chu(
        'Cloudflare không nhận token này. Tạo tunnel mới hoặc dán lại token.',
        'Cloudflare rejected this token. Paste it again or create a new tunnel.',
    )


def _msg_quick_refused():
    return localefmt.chu(
        'Cloudflare chưa cấp được link nhanh (mạng chặn hoặc Cloudflare bận), Naota sẽ thử lại.',
        'Cloudflare could not hand out a quick link (network blocked or Cloudflare busy); '
        'Naota will retry.',
    )


_TOKEN_REJECTED_TEXT = (
    'unauthorized',
    'invalid tunnel secret',
    'provided tunnel token is not valid',
)
_QUICK_REFUSED_TEXT = ('failed to request quick tunnel', 'failed to unmarshal quick tunnel')


def _restart_delay(failures: int) -> int:
    return RESTART_DELAYS[min(failures, len(RESTART_DELAYS) - 1)]


# ---- the supervisor


class TunnelManager:
    """Keeps exactly one cloudflared alive on a background thread for as long as the setting stays on.

    In tailscale mode the same thread turns `tailscale serve` on, keeps an eye on the password and the Tailscale
    login, and turns it back off when it must."""

    def __init__(self, binary_finder=None, installer=None, tailscale_finder=None):
        self._find = binary_finder or find_binary
        self._install = installer or install_binary
        self._ts_find = tailscale_finder or find_tailscale
        self._ts_serving = ''  # the tailscale binary our :443 entry was switched on with
        self._ts_cache = (0.0, None)
        self._guard = threading.RLock()
        self._worker = None
        self._stop_event = threading.Event()
        self._proc = None
        self.log = deque(maxlen=200)
        self._clear('off')

    def _clear(self, state: str):
        # state is one of: off, installing, starting, running, waiting, error
        self.state = state
        self.error = ''
        self.url = ''
        self.ingress = []
        self.mode = ''
        self.since = 0.0
        self.enable_url = ''

    def _fail(self, message: str) -> None:
        self.state = 'error'
        self.error = message

    # -- used by the routes and by main

    def start(self):
        """Launch from the current settings; when already running, restart with them."""
        with self._guard:
            self.stop()
            self._stop_event = threading.Event()
            self._clear('starting')
            self._worker = threading.Thread(
                target=self._supervisor_loop,
                args=(self._stop_event,),
                name='remote-tunnel',
                daemon=True,
            )
            self._worker.start()

    def stop(self, wait: float = 8.0, keep_serve: bool = False):
        """Stop everything. With keep_serve=True (server shutting down) the `tailscale serve` entry stays: it lives in
        tailscaled and the next start applies it again, so the owner's link does not blink during a restart."""
        with self._guard:
            self._stop_event.set()
            self._end_child()
            worker, self._worker = self._worker, None
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(wait)
        if self._ts_serving and not keep_serve:
            tailscale_serve_off(self._ts_serving)
        self._ts_serving = ''
        self._clear('off')

    def autostart(self):
        kill_stray()
        if enabled():
            self.start()

    def tailscale_binary(self) -> str:
        return self._ts_find()

    def tailscale_status(self, fresh: bool = False) -> dict:
        """tailscale_info kept for a few seconds, since Settings polls status repeatedly while starting."""
        checked_at, snapshot = self._ts_cache
        stale = snapshot is None or time.time() - checked_at > TS_STATUS_TTL
        if fresh or stale:
            snapshot = tailscale_info(self._ts_find())
            self._ts_cache = (time.time(), snapshot)
        return snapshot

    def status(self) -> dict:
        settings = section()
        saved_token = str(settings.get('token') or '')
        token = token_info(saved_token) if saved_token else None
        hostnames = [host for host, _ in self.ingress]
        elsewhere = [svc for _, svc in self.ingress if svc and not service_points_here(svc)]
        public_url = self.url
        if not public_url and hostnames:
            public_url = 'https://' + hostnames[0]
        return {
            'enabled': bool(settings.get('enabled')),
            'mode': _mode_of(settings),
            'state': self.state,
            'error': self.error,
            'url': public_url,
            'hostnames': hostnames,
            'service_mismatch': elsewhere,
            'target': local_target(),
            'has_token': bool(token),
            'tunnel_id': (token or {}).get('tunnel_id', '')[:8],
            'binary': bool(self._find()),
            'can_download': bool(asset_name()),
            'password_set': cfgmod.auth_enabled(),
            'since': self.since,
            'tailscale': self.tailscale_status(),
            'enable_url': self.enable_url,
        }

    # -- cloudflared

    def _end_child(self):
        child = self._proc
        if child is None or child.poll() is not None:
            return
        try:
            child.terminate()
            child.wait(5)
        except Exception:
            with contextlib.suppress(Exception):
                child.kill()

    def _take_log_line(self, raw_line: str):
        line = raw_line.rstrip()
        if not line:
            return
        self.log.append(line)
        quick_link = parse_quick_url(line)
        if quick_link and self.mode == 'quick':
            self.url = quick_link
        ingress = parse_ingress(line)
        if ingress is not None:
            self.ingress = ingress
        if any(marker in line for marker in CONNECTED_LOG_TEXT):
            self.state, self.error = 'running', ''
            self.since = self.since or time.time()
        # Look at the wording rather than an ERR level: the quick-tunnel failure is printed with no level at all.
        lowered = line.lower()
        if any(text in lowered for text in _TOKEN_REJECTED_TEXT):
            self.error = _msg_token_rejected()
        elif any(text in lowered for text in _QUICK_REFUSED_TEXT):
            self.error = _msg_quick_refused()

    def _cloudflared_argv(self, program: str, settings: dict):
        env = {name: value for name, value in os.environ.items() if name != 'TUNNEL_TOKEN'}
        if self.mode != 'token':
            return [program, 'tunnel', '--no-autoupdate', '--url', local_target()], env
        env['TUNNEL_TOKEN'] = str(settings.get('token') or '')
        return [program, 'tunnel', '--no-autoupdate', 'run'], env

    def _launch(self, command, env):
        return subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            bufsize=1,
            creationflags=winproc.no_window(),
        )

    def _supervise(self, child, stop: threading.Event) -> None:
        """Wait while cloudflared runs; leave early on stop, or when the password or the setting goes away."""
        checked_at = time.time()
        while child.poll() is None and not stop.is_set():
            if stop.wait(1):
                return
            if time.time() - checked_at < PASSWORD_CHECK_EVERY:
                continue
            checked_at = time.time()
            if not (cfgmod.auth_enabled() and enabled()):
                return

    def _cloudflared_round(self, stop: threading.Event, settings: dict, failures: int):
        """One launch of cloudflared from start to exit. Returns (go on looping?, failure streak)."""
        program = self._find()
        if not program:
            self.state = 'installing'
            try:
                program = self._install()
            except Exception as exc:
                if stop.is_set():
                    return False, failures
                self._fail(str(exc))
                failures += 1
                return not stop.wait(_restart_delay(failures) * 2), failures
        if stop.is_set():
            return False, failures
        command, env = self._cloudflared_argv(program, settings)
        self.state, self.url, self.ingress, self.since = 'starting', '', [], 0.0
        launched_at = time.time()
        try:
            child = self._launch(command, env)
        except Exception as exc:
            self._fail(
                localefmt.chu(
                    f'Không chạy được cloudflared: {exc}', f'Could not start cloudflared: {exc}'
                )
            )
            failures += 1
            return not stop.wait(_restart_delay(failures)), failures
        self._proc = child
        with contextlib.suppress(OSError):
            _pid_path().write_text(str(child.pid))
        log_reader = threading.Thread(
            target=self._pump_log, args=(child,), name='remote-tunnel-log', daemon=True
        )
        log_reader.start()
        self._supervise(child, stop)
        self._end_child()
        log_reader.join(3)
        _discard(_pid_path())
        if stop.is_set():
            return False, failures
        if not cfgmod.auth_enabled():
            return True, failures  # the next pass reports the missing password and ends
        if not enabled():
            return False, failures
        lasted = time.time() - launched_at
        failures = 0 if lasted > HEALTHY_RUN_SECONDS else failures + 1
        self.state = 'waiting'
        if not self.error:
            last_line = self.log[-1] if self.log else ''
            self.error = localefmt.chu(
                f'cloudflared dừng ({child.returncode}). {last_line}'.strip(),
                f'cloudflared stopped ({child.returncode}). {last_line}'.strip(),
            )
        return not stop.wait(_restart_delay(failures)), failures

    def _supervisor_loop(self, stop: threading.Event):
        failures = 0
        while not stop.is_set():
            settings = section()
            if not settings.get('enabled'):
                break
            self.mode = _mode_of(settings)
            if not cfgmod.auth_enabled():
                self._fail(_msg_need_password())
                break
            if self.mode == 'tailscale':
                self._tailscale_loop(stop)
                if stop.is_set() or not enabled():
                    break
                continue  # it returned because the password went away; the next pass says so
            if self.mode == 'token' and not token_info(str(settings.get('token') or '')):
                self._fail(_msg_bad_token())
                break
            keep_going, failures = self._cloudflared_round(stop, settings, failures)
            if not keep_going:
                break
        # When a newer thread has taken over (Reconnect during a slow download), leave its state alone.
        if stop is self._stop_event and self.state != 'error':
            self.state = 'off'

    def _pump_log(self, child):
        # Ends when cloudflared closes its output; a read error just ends it early.
        with contextlib.suppress(Exception):
            for chunk in child.stdout:
                self._take_log_line(chunk)

    # -- tailscale

    def _tailscale_still_wanted(self) -> bool:
        settings = section()
        if not settings.get('enabled') or settings.get('mode') != 'tailscale':
            return False
        return bool(cfgmod.auth_enabled())

    def _give_up_after_pause(self, stop: threading.Event) -> bool:
        """Wait before the next attempt; True when the loop should end instead."""
        return stop.wait(TS_RETRY_EVERY) or not self._tailscale_still_wanted()

    def _report_serve_failure(self, outcome: dict) -> None:
        self.enable_url = outcome['enable_url']
        if self.enable_url:
            self.state = 'waiting'
            self.error = localefmt.chu(
                'Tailscale cần bật HTTPS cho mạng của bạn (làm một lần). Mở link bên dưới, bấm Enable, '
                'Naota tự thử lại.',
                'Tailscale needs HTTPS switched on for your network (once). Open the link below, '
                'click Enable, and Naota retries on its own.',
            )
            return
        printed = outcome['output']
        last_line = printed.splitlines()[-1] if printed else ''
        self._fail(
            localefmt.chu(
                f'Tailscale báo lỗi: {last_line}', f'Tailscale reported an error: {last_line}'
            )
        )

    def _watch_serving(self, stop: threading.Event, binary: str) -> None:
        """While serving: check the password and setting every few seconds and Tailscale's login every 30."""
        checked_at = health_at = time.time()
        while not stop.is_set():
            if stop.wait(1):
                return
            now = time.time()
            if now - checked_at >= PASSWORD_CHECK_EVERY:
                checked_at = now
                if not self._tailscale_still_wanted():
                    tailscale_serve_off(binary)
                    self._ts_serving = ''
                    self.url = ''
                    return
            if now - health_at < _TS_HEALTH_EVERY:
                continue
            health_at = now
            online = self.tailscale_status(fresh=True).get('backend') == 'Running'
            if self.state == 'running' and not online:
                self.state = 'waiting'
                self.error = localefmt.chu(
                    'Tailscale trên máy này vừa tắt hoặc đăng xuất.',
                    'Tailscale on this computer was turned off or signed out.',
                )
            elif self.state == 'waiting' and online:
                self.state, self.error = 'running', ''

    def _tailscale_loop(self, stop: threading.Event):
        """Turn `tailscale serve` on and keep watch. Returns on stop, or once it is no longer allowed (left off)."""
        while not stop.is_set():
            binary = self._ts_find()
            if not binary:
                self._fail(
                    localefmt.chu(
                        'Máy này chưa cài Tailscale.',
                        'Tailscale is not installed on this computer.',
                    )
                )
                if self._give_up_after_pause(stop):
                    return
                continue
            ts_state = self.tailscale_status(fresh=True)
            if ts_state.get('backend') != 'Running':
                self.state = 'waiting'
                self.error = localefmt.chu(
                    'Tailscale trên máy này chưa đăng nhập hoặc đang tắt. Mở app Tailscale để đăng nhập, '
                    'Naota tự thử lại.',
                    'Tailscale on this computer is signed out or off. Open the Tailscale app to sign in; '
                    'Naota retries on its own.',
                )
                if self._give_up_after_pause(stop):
                    return
                continue
            self.state, self.enable_url = 'starting', ''
            outcome = tailscale_serve_on(binary, local_target())
            if stop.is_set():
                # stop() may already have switched serve off while this call was in flight; undo our late "on".
                if outcome['ok']:
                    tailscale_serve_off(binary)
                return
            if not outcome['ok']:
                self._report_serve_failure(outcome)
                if self._give_up_after_pause(stop):
                    return
                continue
            self._ts_serving = binary
            dns_name = ts_state.get('dns_name')
            self.url = outcome['url'] or (f'https://{dns_name}' if dns_name else '')
            self.state, self.error, self.since = 'running', '', time.time()
            self._watch_serving(stop, binary)
            return


MANAGER = TunnelManager()
