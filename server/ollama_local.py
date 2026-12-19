"""Ollama on the owner's own machine: find it, read that machine's hardware, pull and remove models.

Why this differs from grok_cli and antigravity_cli
---------------------------------------------------
For Grok Build or Antigravity, "is it installed" is `shutil.which(<binary>)`, and that answer is
right because the Naota process is the one that will launch the binary to chat: both live on the
same machine by construction.

Ollama is reached over HTTP instead, so the machine running it may be
  - the machine running Naota (the native desktop install), or
  - a different machine entirely (Naota in Docker or on a VPS, Ollama at home over LAN/Tailscale).

So nothing here assumes the first case:
  - "ready" means `GET /api/tags` answers, not "an ollama binary exists next to Naota";
  - models are managed through the HTTP API, never by shelling out to `ollama pull` (that would
    run on Naota's machine, which is usually the wrong one);
  - RAM and GPU are read only when the two are certainly the same machine (`same_host`);
    otherwise the owner is asked.

The same reasoning removed the "Install Ollama for me" button from the first demo: Naota in a
container has neither the right nor any path to run an installer on the owner's physical machine.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
from collections.abc import AsyncIterator
from urllib.parse import urlparse

import httpx

import deploy_info
import localefmt
import winproc  # child processes run silently on Windows, no black console flashing up

# Ollama's documented default port. Only used to pre-fill and complete what the owner types.
CONG_MAC_DINH = 11434
GOI_Y_ENDPOINT = f'http://127.0.0.1:{CONG_MAC_DINH}'

# The owner is watching while we probe, so keep it short: a machine that is off refuses at once,
# but an IP that does not exist on the LAN hangs until the timeout.
PROBE_TIMEOUT_S = 5.0
# A pull moves gigabytes, so it has no overall limit; only connecting is bounded, so a dead
# endpoint cannot hang the request forever.
PULL_TIMEOUT = httpx.Timeout(None, connect=10.0)

_GIB = 1024**3
_LOOPBACK_NAMES = frozenset({'127.0.0.1', 'localhost', '::1', '0.0.0.0'})
_SAME_MACHINE_MODES = frozenset({'native', 'windows'})
_HINT_PORT = 'Ollama dùng 11434'
_HINT_PORT_EN = 'Ollama uses 11434'


class LoiEndpoint(ValueError):
    """The address the owner typed cannot be used. The message is ready to show in the UI."""


def _bad_endpoint(vi: str, en: str) -> LoiEndpoint:
    return LoiEndpoint(localefmt.chu(vi, en))


def _attempt(action, *args, errors=(Exception,), **kwargs):
    """`action(*args, **kwargs)`, or None when it raises one of `errors`."""
    try:
        return action(*args, **kwargs)
    except errors:
        return None


def _ip_or_none(host: str):
    """The address object for an IP literal; None for a host name."""
    return _attempt(ipaddress.ip_address, host, errors=(ValueError,))


def chuan_hoa_endpoint(raw: str) -> str:
    """Validate and normalise the Ollama address the owner typed; raise LoiEndpoint if unusable.

    The server itself calls whatever lands in this field, which makes it an SSRF surface:
    without a fence, `file://` or `http://169.254.169.254` (a cloud VM's metadata service) would
    turn Naota into a relay. The fence lives here, once, instead of in every caller."""
    text = (raw or '').strip().rstrip('/')
    if not text:
        raise _bad_endpoint('Chưa nhập địa chỉ Ollama', 'No Ollama address entered')
    # Someone typing "192.168.1.20:11434" means http; do not make them spell it out.
    parsed = urlparse(text if '://' in text else 'http://' + text)
    if parsed.scheme not in ('http', 'https'):
        raise _bad_endpoint(
            'Địa chỉ phải bắt đầu bằng http:// hoặc https://',
            'The address must start with http:// or https://',
        )
    if not parsed.hostname:
        raise _bad_endpoint(
            'Địa chỉ thiếu tên máy hoặc IP', 'The address is missing a host name or IP'
        )
    # Link-local 169.254.x.x is where AWS, GCP and Azure serve instance metadata: never an Ollama.
    # The IP is parsed in its own helper on purpose. LoiEndpoint is a ValueError, so raising it
    # inside the try that guards ip_address() would be swallowed and the metadata address would
    # slip through; that exact bug happened while this was first written.
    literal = _ip_or_none(parsed.hostname)
    if literal is not None and (
        literal.is_link_local or literal.is_multicast or literal.is_reserved
    ):
        raise _bad_endpoint(
            'Địa chỉ này không phải một máy chạy Ollama',
            'This address is not a machine running Ollama',
        )
    if parsed.path not in ('', '/'):
        raise _bad_endpoint(
            'Chỉ nhập địa chỉ máy chủ, không kèm đường dẫn (vd http://127.0.0.1:11434)',
            'Enter only the server address, without a path (e.g. http://127.0.0.1:11434)',
        )
    # A bare http host gets Ollama's port, not 80. Real case: an owner typed only the VPS IP,
    # Naota went to port 80, hit that server's own web server and got a 301 that said nothing
    # about Ollama. Port 80 is almost never Ollama and 11434 almost always is.
    # https without a port is left alone: that is a reverse proxy on 443 on purpose, and adding
    # 11434 would break exactly the setup the owner built.
    if parsed.scheme == 'http' and parsed.port is None:
        return f'http://{parsed.hostname}:{CONG_MAC_DINH}'
    return f'{parsed.scheme}://{parsed.netloc}'


def la_ip_cong_khai(endpoint: str) -> bool:
    """Is this address a public IP that the whole Internet can reach?

    This never blocks anything: using another machine over the Internet is allowed. But Ollama
    has no password, so exposing it on a public IP is running a model server for anyone. The
    owner must hear that at connect time, not in a guide they read once and forgot."""
    # An unusable address (LoiEndpoint, or a port urlparse cannot read) gives no verdict,
    # and neither does a domain name.
    host = _attempt(lambda: urlparse(chuan_hoa_endpoint(endpoint)).hostname, errors=(ValueError,))
    literal = _ip_or_none(host or '')
    return literal is not None and literal.is_global


def same_host(endpoint: str) -> bool:
    """Is Ollama certainly on the same machine as Naota?

    Both must hold: the address points back at this machine AND Naota is not in a container.
    Without the second half, `127.0.0.1` inside Docker would be read as the owner's computer,
    which is the very mistake that held this feature back at first."""
    host = _attempt(lambda: urlparse(endpoint or '').hostname, errors=(ValueError,))
    loopback = (host or '').lower() in _LOOPBACK_NAMES
    return loopback and deploy_info.deploy_mode() in _SAME_MACHINE_MODES


def _request_headers(key: str | None) -> dict:
    # A home Ollama has no auth, yet some owners put it behind a reverse proxy. Send a Bearer
    # only when there is a key: bare Ollama ignores unknown headers, a strict proxy may not.
    bearer = {'Authorization': f'Bearer {key}'} if key else {}
    return {'Content-Type': 'application/json', **bearer}


async def _send(method: str, endpoint: str, path: str, key, timeout, body=None):
    """One request to the Ollama API at `endpoint` (validated first); returns the response."""
    url = chuan_hoa_endpoint(endpoint) + path
    async with httpx.AsyncClient(timeout=timeout) as client:
        return await client.request(method, url, headers=_request_headers(key), json=body)


async def _empty_on_error(pending) -> list:
    """Await a side lookup; any failure becomes [] so it never breaks the screen."""
    try:
        return await pending
    except Exception:
        return []


def _unreachable(error: str) -> dict:
    return {'reachable': False, 'models': [], 'error': error}


def _redirect_message(status: int) -> str:
    # A 3xx means something answered but sent us elsewhere: the classic sign of pointing at a web
    # server (port 80/443 bouncing to HTTPS). A bare status code gives the owner nothing to go on;
    # naming the cause lets them fix it straight away.
    return localefmt.chu(
        f'Địa chỉ này trả về chuyển hướng (mã {status}), tức là một '
        'web server chứ không phải Ollama. Ollama nghe ở cổng 11434 - kiểm '
        'tra lại xem đã ghi đúng cổng chưa.',
        f'This address returns a redirect (code {status}), so it is a '
        'web server, not Ollama. Ollama listens on port 11434 - check that '
        'the port is right.',
    )


def _read_tags(response) -> dict:
    """Turn a /api/tags answer into probe()'s result."""
    status = response.status_code
    if 300 <= status < 400:
        return _unreachable(_redirect_message(status))
    if status != 200:
        return _unreachable(
            localefmt.chu(f'Máy chủ trả lỗi {status}', f'The server returned error {status}')
        )
    try:
        payload = response.json() or {}
    except ValueError:
        # 200 but not JSON: some server lives there, just not Ollama.
        return _unreachable(
            localefmt.chu(
                'Địa chỉ này có máy chủ trả lời nhưng không phải Ollama. Kiểm tra '
                f'lại cổng ({_HINT_PORT}).',
                'A server answers at this address but it is not Ollama. Check '
                f'the port ({_HINT_PORT_EN}).',
            )
        )
    if 'models' in payload:
        return {'reachable': True, 'models': payload.get('models') or [], 'error': None}
    return _unreachable(
        localefmt.chu(
            f'Địa chỉ này trả lời nhưng không giống Ollama. Kiểm tra lại cổng ({_HINT_PORT}).',
            'This address answers but does not look like Ollama. Check the port '
            f'({_HINT_PORT_EN}).',
        )
    )


async def probe(endpoint: str, key: str | None = None) -> dict[str, object]:
    """Is Ollama alive at this address, and which models does it hold?

    `GET /api/tags` is the liveness check and the data in one call, so no separate ping."""
    try:
        chuan_hoa_endpoint(endpoint)
    except LoiEndpoint as problem:
        return _unreachable(str(problem))
    try:
        return _read_tags(await _send('GET', endpoint, '/api/tags', key, PROBE_TIMEOUT_S))
    except httpx.ConnectError:
        reason = localefmt.chu(
            'Không nối được. Ollama đã chạy chưa, và địa chỉ có đúng không?',
            'Could not connect. Is Ollama running, and is the address right?',
        )
    except httpx.TimeoutException:
        reason = localefmt.chu(
            'Hết giờ chờ - máy không trả lời', 'Timed out - the machine did not answer'
        )
    except Exception as problem:
        reason = str(problem)[:200]
    return _unreachable(reason)


async def _loaded_models(endpoint, key) -> list:
    response = await _send('GET', endpoint, '/api/ps', key, PROBE_TIMEOUT_S)
    ok = response.status_code == 200
    return ((response.json() or {}).get('models') or []) if ok else []


async def running_models(endpoint: str, key: str | None = None) -> list[dict]:
    """Models loaded in RAM/VRAM right now (`GET /api/ps`); [] on any failure."""
    return await _empty_on_error(_loaded_models(endpoint, key))


# A model that cannot chat must not be offered as the Main Model. Guessing from the name catches
# `embeddinggemma`, `nomic-embed-text` and `mxbai-embed-large`, but misses popular ones without
# "embed" in the name: `all-minilm`, `bge-m3`, `paraphrase-multilingual`. Choosing one of those
# as the main model kills every chat turn with an obscure error.
_EMBEDDING_NAME = re.compile(r'embed|all-minilm|bge-|gte-|paraphrase-', re.I)


async def _model_capabilities(endpoint, model, key) -> list:
    body = {'model': model, 'name': model}
    response = await _send('POST', endpoint, '/api/show', key, PROBE_TIMEOUT_S, body)
    listed = (response.json() or {}).get('capabilities') if response.status_code == 200 else None
    return [str(item).lower() for item in listed] if isinstance(listed, list) else []


async def kha_nang(endpoint: str, model: str, key: str | None = None) -> list[str]:
    """A model's `capabilities` from `POST /api/show`; [] if unreachable or an older Ollama.

    Recent Ollama answers e.g. ["completion", "tools"] or ["embedding"]. That answer comes from
    the machine actually running the model, so it beats any guess from the name."""
    return await _empty_on_error(_model_capabilities(endpoint, model, key))


def chat_duoc(model: str, capabilities=None) -> bool:
    """Can this model serve as the main (chat) model?

    Ollama's own answer wins; only without it do we fall back to the name. That order is on
    purpose: the name guess is wrong both ways, capabilities are right by definition."""
    if capabilities:
        return 'embedding' not in capabilities
    return _EMBEDDING_NAME.search(model or '') is None


async def delete_model(endpoint: str, model: str, key: str | None = None) -> dict[str, object]:
    chuan_hoa_endpoint(endpoint)  # an unusable address raises to the caller, as before any I/O
    body = {'model': model, 'name': model}
    try:
        response = await _send('DELETE', endpoint, '/api/delete', key, PROBE_TIMEOUT_S * 4, body)
        status = response.status_code
        if status in (200, 204):
            return {'ok': True}
        prefix = localefmt.chu(f'Ollama trả lỗi {status}: ', f'Ollama returned error {status}: ')
        return {'ok': False, 'error': prefix + response.text[:200]}
    except Exception as problem:
        return {'ok': False, 'error': str(problem)[:200]}


_NOT_AN_EVENT = object()


def _progress_event(raw_line):
    """One streamed line as a JSON value, or _NOT_AN_EVENT for a blank or non-JSON line.

    Ollama streams one JSON object per line; anything else is skipped rather than fatal."""
    line = (raw_line or '').strip()
    if not line:
        return _NOT_AN_EVENT
    try:
        return json.loads(line)
    except json.JSONDecodeError:
        return _NOT_AN_EVENT


async def pull_stream(endpoint: str, model: str, key: str | None = None) -> AsyncIterator[dict]:
    """Pull a model, yielding each progress event Ollama sends.

    To cancel, the caller simply stops iterating. Ollama has no cancel endpoint, and its docs say
    the next pull resumes by digest, so closing the connection loses nothing and leaves nothing
    to clean up."""
    url = chuan_hoa_endpoint(endpoint) + '/api/pull'
    body = {'model': model, 'name': model, 'stream': True}
    async with httpx.AsyncClient(timeout=PULL_TIMEOUT) as client:
        async with client.stream('POST', url, headers=_request_headers(key), json=body) as reply:
            status = reply.status_code
            if status == 200:
                async for raw_line in reply.aiter_lines():
                    event = _progress_event(raw_line)
                    if event is not _NOT_AN_EVENT:
                        yield event
            else:
                await reply.aread()
                message = localefmt.chu(
                    f'Ollama trả lỗi {status}', f'Ollama returned error {status}'
                )
                yield {'status': 'error', 'error': message}


# --- Hardware of this machine ------------------------------------------------------------
# Meaningful only when same_host() is True. Ollama has no endpoint reporting the RAM or GPU of its
# own machine, so for a remote address Naota cannot know and has to ask the owner.


def _chay(cmd: list[str]) -> str:
    """Run an information command; its stdout, or "" when the command is missing or fails."""
    if shutil.which(cmd[0]) is None:
        return ''
    done = _attempt(
        subprocess.run,
        cmd,
        errors=(OSError, subprocess.SubprocessError),
        capture_output=True,
        text=True,
        timeout=6,
        creationflags=winproc.no_window(),
    )
    ok = done is not None and done.returncode == 0
    return done.stdout if ok else ''


def _gib(byte_count) -> float:
    return round(byte_count / _GIB, 1)


def _number(text, cast):
    """`cast(text)`, or None when the text is not a number."""
    return _attempt(cast, text, errors=(TypeError, ValueError))


def _ram_from_psutil() -> float:
    import psutil

    return _gib(psutil.virtual_memory().total)


def _memtotal_line():
    with open('/proc/meminfo', encoding='utf-8') as meminfo:
        return next((row for row in meminfo if row.startswith('MemTotal:')), None)


def _ram_from_proc():
    # Linux; the MemTotal line is in kB. Only a missing file is quiet: a malformed line raises.
    total_line = _attempt(_memtotal_line, errors=(OSError,))
    return None if total_line is None else round(int(total_line.split()[1]) / (1024**2), 1)


def _ram_from_windows():
    # GlobalMemoryStatusEx through ctypes: nothing extra to install.
    import ctypes

    dword, qword = ctypes.c_ulong, ctypes.c_ulonglong

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ('dwLength', dword),
            ('dwMemoryLoad', dword),
            ('ullTotalPhys', qword),
            ('ullAvailPhys', qword),
            ('ullTotalPageFile', qword),
            ('ullAvailPageFile', qword),
            ('ullTotalVirtual', qword),
            ('ullAvailVirtual', qword),
            ('ullAvailExtendedVirtual', qword),
        ]

    status = MemoryStatusEx()
    status.dwLength = ctypes.sizeof(MemoryStatusEx)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return _gib(status.ullTotalPhys)


def _ram_gb() -> float:
    """Total RAM in GB; 0.0 means it could not be read and the caller must ask the owner.

    psutil is not a Naota dependency, so it is only a bonus: every other reader below is the
    standard library. The Windows reader matters most, since a personal Naota install is most
    often on Windows and would otherwise always report 0."""
    found = _attempt(_ram_from_psutil)
    if found is None:
        found = _ram_from_proc()
    if found is None and os.name == 'nt':
        found = _attempt(_ram_from_windows)
    if found is not None:
        return found
    # macOS reports bytes.
    reported = _number(_chay(['sysctl', '-n', 'hw.memsize']).strip(), int)
    return 0.0 if reported is None else _gib(reported)


def _nvidia_gpu():
    report = _chay(['nvidia-smi', '--query-gpu=name,memory.total', '--format=csv,noheader,nounits'])
    if not report.strip():
        return None
    columns = [cell.strip() for cell in report.strip().splitlines()[0].split(',')]
    if len(columns) < 2:
        return None
    mib = _number(columns[1], float)
    return columns[0], 0.0 if mib is None else round(mib / 1024, 1)


def _amd_gpu():
    report = _chay(['rocm-smi', '--showmeminfo', 'vram', '--csv'])
    if not report.strip():
        return None
    cells = (cell for row in report.splitlines() for cell in row.split(','))
    numbers = (_number(cell.strip(), int) for cell in cells)
    # The first cell holding a byte count above 1 GiB is the VRAM size.
    vram = next((value for value in numbers if value is not None and value > _GIB), None)
    return 'GPU AMD', 0.0 if vram is None else _gib(vram)


def _detect_gpu() -> tuple:
    """(GPU name, VRAM in GB): NVIDIA first, then AMD, then Apple Silicon."""
    found = _nvidia_gpu() or _amd_gpu()
    if found:
        return found
    # Apple Silicon shares one memory pool between CPU and GPU, so there is no separate VRAM.
    # Say so rather than invent a figure: model suggestions read has_gpu and treat vram_gb=0 as
    # "size by RAM".
    on_apple = deploy_info.host_platform() == 'mac' and la_apple_silicon()
    return (APPLE_GPU, 0.0) if on_apple else ('', 0.0)


APPLE_GPU = 'Apple Silicon (bộ nhớ dùng chung)'


def _command_text(*cmd: str) -> str:
    return _chay(list(cmd)) or ''


def la_apple_silicon() -> bool:
    """Does this Mac have an Apple chip? Ask the hardware, not `uname -m`.

    An Intel build of Python under Rosetta sees `uname -m` as x86_64, so M-series Macs used to
    report "no GPU" and get "runs on CPU and RAM" suggestions while `ollama ps` showed 100% GPU
    (seen for real). `hw.optional.arm64` is 1 even under Rosetta."""
    checks = (
        lambda: _command_text('sysctl', '-n', 'hw.optional.arm64').strip() == '1',
        lambda: 'apple' in _command_text('sysctl', '-n', 'machdep.cpu.brand_string').lower(),
        lambda: 'arm' in _command_text('uname', '-m').lower(),
    )
    return any(check() for check in checks)


def detect_specs() -> dict[str, object]:
    """Hardware of the machine running NAOTA. Callers check same_host() first.

    When RAM cannot be read the source is "unknown", never "auto". That matters: "auto" means
    the figure is trusted and suggestions use it silently. A 64 GB machine misread as 0 yet
    labelled "auto" would be offered only sub-8 GB models with no hint anything went wrong, a
    silent failure. With "unknown" the UI shows a manual field and the suggestions say plainly
    they are guessing on the safe side."""
    gpu_name, vram_gb = _detect_gpu()
    ram_gb = _ram_gb()
    return {
        'source': 'auto' if ram_gb > 0 else 'unknown',
        'ram_gb': ram_gb,
        'has_gpu': bool(gpu_name),
        'vram_gb': vram_gb,
        'gpu_name': gpu_name,
    }
