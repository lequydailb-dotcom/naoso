"""The Browser page: a real Chromium running on Naota's own machine, streamed live to the dashboard.

Full spec: docs/dev/2026-12-trinh-duyet-tren-naota-spec.txt. The owner signs in to sites here
(codes, captchas and all) and saves the session to the Cookies vault, which is where the AI finds
it (`naota_login`). The rules that shape this module:

- The AI never sees or drives this browser; it has its own (Playwright MCP). Nothing here is an MCP
  Hub tool. The Cookies vault is the only link between the two (D1, D2, D3).
- All tabs share one private browser context (Target.createBrowserContext), so cookies live in
  memory and never in the profile on disk (D4). Sign-ins tied to the vault are written back to it
  before the browser stops.
- Naota speaks the DevTools protocol itself (cdp_client.py): through a pipe on Linux and macOS,
  so no port is open, and through 127.0.0.1 on Windows (D6).
- One viewer at a time (D7). The browser starts with the first viewer and stops after
  NAOTA_BROWSER_IDLE_MIN minutes with nobody watching (D8); NAOTA_BROWSER_MAX_TABS caps the tabs.
- The picture is a JPEG screencast. Chromium sends a new frame only after the previous one is
  acknowledged, and that acknowledgement waits for the dashboard to report it drew the frame, so a
  slow connection gets fewer frames rather than a growing delay.

HTTP and the WebSocket live in routes/browser.py; this module has no idea about either.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import platform
import re
import secrets
import shutil
import signal
import struct
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote_plus, urlparse

import browser_downloads
import cdp_client
import lang_registry
import localefmt
import login_vault
import winproc
from cdp_client import CdpError

_IDLE_MIN_DEFAULT = 10
_TABS_DEFAULT = 6
_DOWNLOAD_MB_DEFAULT = 200
DEFAULT_SEARCH = 'https://www.google.com/search?q=%s'
_MIN_FREE_MB = 300
DEVTOOLS_WAIT_S = 30
MAX_URL = 4000
_TEXT_MAX = 20000
_BACKSPACE_MAX = 200
_COPY_MAX = 100_000
_QUALITY_TOP = 60
_QUALITY_FLOOR = 40
PHONE_DESKTOP_WIDTH = 1280
_INPUT_KINDS = frozenset(('mouse', 'wheel', 'touch', 'key', 'text', 'backspace'))
_EDIT_COMMANDS = frozenset(('selectAll', 'undo', 'redo', 'cut'))
_BUTTON_MASK = {'left': 1, 'right': 2, 'middle': 4, 'none': 0}
_DENIED = ('geolocation', 'notifications', 'camera', 'microphone', 'clipboard-read', 'midi')
_TAG = '[browser]'
_BLANK = 'about:blank'


class PanelError(Exception):
    """A refusal written for the owner, plus a code the dashboard can react to."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _not_running() -> PanelError:
    return PanelError(
        'not_running', localefmt.chu('Trình duyệt chưa bật.', 'The browser is not running.')
    )


def _env_number(name: str, default: int, low: int, high: int) -> int:
    raw = str(os.getenv(name, '')).strip()
    try:
        number = int(raw or default)
    except ValueError:
        number = default
    return min(high, max(low, number))


def enabled() -> bool:
    switch = str(os.getenv('NAOTA_BROWSER', '1')).strip().lower()
    return switch not in {'0', 'off', 'false', 'no'}


def idle_minutes() -> int:
    return _env_number('NAOTA_BROWSER_IDLE_MIN', _IDLE_MIN_DEFAULT, 1, 24 * 60)


def max_tabs() -> int:
    return _env_number('NAOTA_BROWSER_MAX_TABS', _TABS_DEFAULT, 1, 30)


def max_download_bytes() -> int:
    megabytes = _env_number('NAOTA_BROWSER_MAX_DOWNLOAD_MB', _DOWNLOAD_MB_DEFAULT, 1, 10_000)
    return megabytes << 20


def search_template() -> str:
    """NAOTA_BROWSER_SEARCH when it is an http(s) address with a %s slot, else Google."""
    chosen = str(os.getenv('NAOTA_BROWSER_SEARCH', '') or '').strip()
    if '%s' in chosen and chosen.startswith(('https://', 'http://')):
        return chosen
    return DEFAULT_SEARCH


def _low_memory(free_mb) -> bool:
    return free_mb is not None and free_mb < _MIN_FREE_MB


# ---- helpers with no browser behind them (unit tested directly) ----

_SCHEME = re.compile(r'^([a-zA-Z][a-zA-Z0-9+.-]*):')
_HOSTLIKE = re.compile(
    r'^(localhost|\[[0-9a-fA-F:]+\]|[\w-]+(\.[\w-]+)+)(:\d{1,5})?([/?#].*)?$', re.UNICODE
)
_HOST_END = re.compile(r'[/?#]')
_DOTTED_NUMBERS = re.compile(r'[\d.]+')
# Schemes that are refused outright even without "//" ("javascript:alert(1)" is not a search).
_REFUSED_SCHEMES = frozenset(
    (
        'javascript',
        'data',
        'file',
        'chrome',
        'about',
        'view-source',
        'blob',
        'filesystem',
        'devtools',
        'chrome-extension',
        'vbscript',
    )
)


def normalize_address(text: str, template: str = DEFAULT_SEARCH) -> str:
    """The address the bar opens for what the owner typed; '' when it is refused.

    One word with a dot opens as a site (https:// in front, http:// for localhost and IP
    addresses); anything else is searched. Only http, https and about:blank ever open, so the bar
    cannot read the server's files (file://) or run script (javascript:, data:, chrome://)."""
    typed = str(text or '').strip()
    if not typed or len(typed) > MAX_URL:
        return ''
    if typed.lower() == _BLANK:
        return _BLANK
    scheme = _SCHEME.match(typed)
    if scheme and '://' in typed[: len(scheme.group(0)) + 2]:
        if scheme.group(1).lower() not in ('http', 'https'):
            return ''
        return typed if urlparse(typed).hostname else ''
    if ' ' not in typed and _HOSTLIKE.match(typed):
        host = _HOST_END.split(typed, 1)[0]
        if not host.startswith('['):
            host = host.rsplit(':', 1)[0]
        local = host == 'localhost' or host.startswith('[') or bool(_DOTTED_NUMBERS.fullmatch(host))
        return ('http://' if local else 'https://') + typed
    if scheme and scheme.group(1).lower() in _REFUSED_SCHEMES:
        return ''
    return template.replace('%s', quote_plus(typed))


def viewport_for(w, h, dpr, mode: str, phone: bool) -> dict:
    """The page size Chromium renders for a w x h (CSS pixels) viewer area.

    Desktop mode uses the area's own size at 1x; on a phone it renders a real 1280-wide desktop
    layout that the dashboard shrinks to fit. Phone mode renders a mobile page at min(dpr, 2): 1x on
    a 390px frame is too blurry to read, 2x costs about one desktop frame. Nothing sharper is
    offered, since this page is for signing in and light use and bandwidth matters more."""
    try:
        width, height, ratio = float(w), float(h), float(dpr)
    except (TypeError, ValueError):
        width, height, ratio = 1280.0, 800.0, 1.0
    # Upper bound first: a NaN then lands on the bound, not on the floor.
    width = int(max(200, min(3840, width)))
    height = int(max(200, min(2400, height)))
    ratio = max(1.0, min(4.0, ratio))
    if mode == 'mobile':
        # On a computer screen phone mode is a phone-wide page the dashboard centres.
        return {
            'width': width if phone else min(width, 412),
            'height': height,
            'deviceScaleFactor': min(ratio, 2.0),
            'mobile': True,
        }
    if not phone:
        return {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': False}
    scaled = PHONE_DESKTOP_WIDTH * height / width
    return {
        'width': PHONE_DESKTOP_WIDTH,
        'height': int(min(3000, max(400, scaled))),
        'deviceScaleFactor': 1,
        'mobile': False,
    }


_LOOPBACK_NAMES = ('127.*', 'localhost', '[::1]', '0.0.0.0', '[::]')
_METADATA_HOSTS = (
    '169.254.169.254',
    'metadata.google.internal',
    '[fd00:ec2::254]',
    '100.100.100.200',
)


def block_patterns(naota_port: int, extra_ports=()) -> list:
    """Fetch.enable patterns for the few places a page must never reach (spec 5.12): Naota itself
    and the cloud metadata services. Everything else stays reachable, the LAN and other local
    ports too."""
    urls = []
    for port in (int(p) for p in (naota_port, *extra_ports) if p):
        urls.extend(f'*://{name}:{port}/*' for name in _LOOPBACK_NAMES)
        if port not in (80, 443):
            # A domain that resolves to 127.0.0.1 would get past the names above. Naota's port is
            # rare enough on the web to block on any host.
            urls.append(f'*://*:{port}/*')
    urls.extend(f'*://{host}/*' for host in _METADATA_HOSTS)
    return [{'urlPattern': url, 'requestStage': 'Request'} for url in urls]


def frame_packet(header: dict, jpeg: bytes) -> bytes:
    """One screencast frame for the dashboard: the JSON header's length (4 bytes, big-endian), the
    header, then the JPEG bytes."""
    encoded = json.dumps(header, separators=(',', ':')).encode('utf-8')
    return b''.join((struct.pack('>I', len(encoded)), encoded, jpeg))


def _brand_list(chromium: str, chrome: str, other: str) -> list:
    return [
        {'brand': 'Chromium', 'version': chromium},
        {'brand': 'Google Chrome', 'version': chrome},
        {'brand': 'Not-A.Brand', 'version': other},
    ]


def user_agents(product_ua: str, version: str, os_name: str) -> dict:
    """Desktop and phone user agents built from the real one, minus "HeadlessChrome": several
    sign-in pages turn away a browser that admits it is headless."""
    full = re.sub(r'[^\d.]', '', version.split('/')[-1]) or '120.0.0.0'
    major = full.split('.')[0]
    engine = f'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0'
    desktop = (product_ua or '').replace('HeadlessChrome', 'Chrome')
    if not desktop:
        desktop = f'Mozilla/5.0 (X11; Linux x86_64) {engine} Safari/537.36'
    phone = f'Mozilla/5.0 (Linux; Android 10; K) {engine} Mobile Safari/537.36'
    brands = _brand_list(major, major, '99')
    full_brands = _brand_list(full, full, '99.0.0.0')

    def hints(mobile: bool, platform_name: str) -> dict:
        return {
            'brands': brands,
            'fullVersionList': full_brands,
            'fullVersion': full,
            'platform': platform_name,
            'platformVersion': '',
            'architecture': '' if mobile else 'x86',
            'model': '',
            'mobile': mobile,
        }

    desktop_platform = {'windows': 'Windows', 'darwin': 'macOS'}.get(os_name, 'Linux')
    return {
        'desktop': (desktop, hints(False, desktop_platform)),
        'mobile': (phone, hints(True, 'Android')),
    }


def _windows() -> bool:
    """Whether the browser is started the Windows way (DevTools on a port, inside a Job object).
    A function so tests can pretend."""
    return os.name == 'nt'


def _rmtree_patiently(path: Path) -> None:
    """Delete a folder, retrying briefly on Windows. Blocking: call it in a thread from async code.

    Chrome's crash handler inherits the browser's stderr and lives on for a moment after it, holding
    stderr.txt open so the profile cannot go yet. Elsewhere one attempt is enough; whatever is left
    is swept later by cleanup_leftovers()."""
    attempts = 30 if _windows() else 1
    for _ in range(attempts):
        shutil.rmtree(path, ignore_errors=True)
        if not os.path.exists(path):
            return
        time.sleep(0.1)


def accept_language(lang: str) -> str:
    """Accept-Language for the UI language: its locale, its bare code, then English, with falling q
    values. Built from the language registry, so a new language needs nothing here."""
    entry = lang_registry.get(lang)
    ordered = []
    for tag in (entry.number_locale, entry.code, 'en-US', 'en'):
        if tag and tag not in ordered:
            ordered.append(tag)
    weighted = [ordered[0]] if ordered else []
    weighted += [f'{tag};q={1 - rank / 10:.1f}' for rank, tag in enumerate(ordered) if rank]
    return ','.join(weighted)


def mem_available_mb() -> Optional[int]:
    """MemAvailable from /proc/meminfo in MB; None where that cannot be read (not Linux)."""
    try:
        with open('/proc/meminfo', 'r', encoding='ascii') as meminfo:
            for row in meminfo:
                if row.startswith('MemAvailable:'):
                    return int(row.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None  # not Linux, or no MemAvailable line


def _process_group(pid_dir: str) -> Optional[int]:
    """The process group of /proc/<pid>; None when it cannot be read."""
    try:
        with open(f'/proc/{pid_dir}/stat', 'r', encoding='utf-8', errors='replace') as stat:
            line = stat.read()
        # Fields after the command name, which sits in parentheses and may contain spaces.
        return int(line.rsplit(')', 1)[1].split()[2])
    except (OSError, ValueError, IndexError):
        return None


def _process_kb(pid_dir: str) -> int:
    """Memory of one process in kB: PSS from smaps_rollup, else resident pages from statm."""
    try:
        with open(f'/proc/{pid_dir}/smaps_rollup', 'r', encoding='ascii') as rollup:
            for row in rollup:
                if row.startswith('Pss:'):
                    return int(row.split()[1])
        return 0
    except (OSError, ValueError):
        pass
    try:
        with open(f'/proc/{pid_dir}/statm', 'r', encoding='ascii') as statm:
            pages = int(statm.read().split()[1])
        return pages * (os.sysconf('SC_PAGE_SIZE') // 1024)
    except (OSError, ValueError, IndexError):
        return 0


def tree_memory_mb(pid: int) -> Optional[int]:
    """PSS of the browser's whole process group (it and its helpers) in MB; Linux only."""
    if not pid or not os.path.isdir('/proc'):
        return None
    try:
        entries = os.listdir('/proc')
    except OSError:
        return None
    kilobytes = sum(
        _process_kb(entry) for entry in entries if entry.isdigit() and _process_group(entry) == pid
    )
    return kilobytes // 1024


def find_executable() -> tuple:
    """(path, kind) of the browser to run, kind being custom, downloaded or system; ('', 'missing')
    when there is none.

    Looked for in this order (spec 5.2): NAOTA_BROWSER_PATH; a build downloaded on the Tools page,
    the headless shell first (about half the memory of full Chromium); the system Chrome or Edge,
    run with --headless=new."""
    custom = str(os.getenv('NAOTA_BROWSER_PATH', '') or '').strip()
    if custom and os.path.isfile(custom) and os.access(custom, os.X_OK):
        return custom, 'custom'
    import optional_tools

    downloaded = sorted(
        optional_tools._cac_ban_da_tai(),
        key=lambda folder: not folder.name.startswith('chromium_headless_shell'),
    )
    for folder in downloaded:
        binary = optional_tools._binary_trong(folder)
        if binary:
            return binary, 'downloaded'
    installed = optional_tools._chrome_he_thong()
    if installed:
        return installed, 'system'
    return '', 'missing'


def missing_reason() -> str:
    """Why no browser is available, worded for the page: this Docker image lacks the libraries, or
    nothing has been downloaded yet."""
    import optional_tools

    if str(os.getenv(optional_tools.ENV_DEPS, '')).strip() != '0':
        return localefmt.chu(
            'Máy này chưa có trình duyệt. Tải bản Chromium ở trang Công cụ.',
            'This machine has no browser yet. Download Chromium on the Tools page.',
        )
    return localefmt.chu(
        'Bản Docker này được build không kèm thư viện cho Chromium (WITH_BROWSER_DEPS=0), nên '
        'trình duyệt không chạy được ở đây.',
        "This Docker image was built without Chromium's libraries (WITH_BROWSER_DEPS=0), so the "
        'browser cannot run here.',
    )


def _is_headless_shell(path: str) -> bool:
    """Whether the binary is Chromium's headless shell (it needs no --headless flag)."""
    if 'headless' in Path(path).name.lower():
        return True
    return 'headless_shell' in path.replace('\\', '/').lower()


# ---- state ----


@dataclass
class Tab:
    id: str
    url: str = _BLANK
    title: str = ''
    session: str = ''
    loading: bool = False
    crashed: bool = False
    sleeping: bool = False
    can_back: bool = False
    can_forward: bool = False
    mode: str = ''  # user-agent mode last applied: "desktop" or "mobile"
    metrics: tuple = ()
    casting: bool = False
    # Opened by Naota (New tab, the first tab, a woken tab) rather than by a page's window.open.
    own: bool = False

    def public(self) -> dict:
        # The dashboard shows its start page only on a blank tab Naota opened. A page may open a
        # blank window and write into it (a receipt, a print preview), and that one must stay seen.
        names = ('id', 'title', 'url', 'loading', 'crashed', 'sleeping', 'own')
        return {name: getattr(self, name) for name in names}


class Viewer:
    """One dashboard connection. The route copies `outbox` into the WebSocket; None closes it."""

    _BACKLOG_MAX = 300

    def __init__(self, brain_root: str = ''):
        self.id = secrets.token_hex(4)
        self.brain_root = brain_root
        self.outbox: asyncio.Queue = asyncio.Queue()
        self.inputs: asyncio.Queue = asyncio.Queue()
        self.paused = False
        self.gone = False
        self.input_task: Optional[asyncio.Task] = None

    def send(self, obj) -> None:
        if self.gone:
            return
        if self.outbox.qsize() <= self._BACKLOG_MAX:
            self.outbox.put_nowait(obj)
            return
        # Nothing is draining the socket: the viewer is dead. Drop it instead of growing forever.
        self.close()

    def close(self) -> None:
        if self.gone:
            return
        self.gone = True
        self.outbox.put_nowait(None)


@dataclass
class PanelDeps:
    state_dir: Callable[[], Path]
    naota_port: Callable[[], int]
    vault: Callable[[], Optional[object]] = lambda: login_vault.current()
    ui_lang: Callable[[], str] = lambda: localefmt.ngon_ngu_giao_dien()


@dataclass
class _Cast:
    """Screencast flow control and the adaptive JPEG quality."""

    seq: int = 0
    # (seq, cdp session, frame session id, sent at): the frame on its way, not acknowledged yet
    pending: Optional[tuple] = None
    # (header, jpeg, cdp session, frame session id): the newest frame, waiting for its turn
    held: Optional[tuple] = None
    quality: int = _QUALITY_TOP
    latency: float = 0.0
    changed_at: float = 0.0


@dataclass
class _Run:
    """What exists only while a browser process is running."""

    proc: subprocess.Popen
    conn: cdp_client.CdpConnection
    context: str
    profile: Path
    download_dir: Path
    kind: str
    agents: dict
    started_at: float = field(default_factory=time.time)
    extra_ports: tuple = ()
    # Windows: the Job object that takes the browser down with Naota (winproc.job_kill_on_close)
    job: object = None


_AUTO_ATTACH = {'autoAttach': True, 'waitForDebuggerOnStart': True, 'flatten': True}
_RUN_WAITING = 'Runtime.runIfWaitingForDebugger'
_FRAME_ACK = 'Page.screencastFrameAck'
_CLOSE_TARGET = 'Target.closeTarget'


class BrowserPanel:
    # CDP events not tied to one page session: method -> handler(params, session)
    _TARGET_EVENTS = {
        'Target.attachedToTarget': '_on_attached',
        'Target.detachedFromTarget': '_on_detached',
        'Target.targetInfoChanged': '_on_info_changed',
        'Target.targetDestroyed': '_on_destroyed',
        'Target.targetCrashed': '_on_target_crashed',
    }
    # Events of a tab's page session: method -> handler(tab, params)
    _PAGE_EVENTS = {
        'Page.screencastFrame': '_on_frame',
        'Page.frameStartedLoading': '_on_load_started',
        'Page.frameStoppedLoading': '_on_load_stopped',
        'Page.navigatedWithinDocument': '_on_same_document',
        'Page.frameNavigated': '_on_navigated',
        'Page.javascriptDialogOpening': '_on_dialog',
        'Page.javascriptDialogClosed': '_on_dialog_closed',
        'Inspector.targetCrashed': '_on_renderer_crashed',
    }
    # Dashboard packets that work with or without a browser: kind -> handler(viewer, msg)
    _ANY_TIME = {
        'ack': '_do_ack',
        'pause': '_do_pause',
        'resume': '_do_resume',
        'resize': '_do_resize',
        'start': '_do_start',
    }
    # Packets that need the browser: kind -> handler(viewer, msg, active tab or None)
    _WHILE_RUNNING = {
        'navigate': '_do_navigate',
        'back': '_do_history',
        'forward': '_do_history',
        'reload': '_do_reload',
        'stop': '_do_stop_loading',
        'tab_new': '_do_tab_new',
        'tab_close': '_do_tab_close',
        'tab_switch': '_do_tab_switch',
        'dialog_answer': '_do_dialog_answer',
        'copy_request': '_do_copy',
        'open': '_do_open',
    }
    # Input packets: kind -> handler(conn, session, tab, msg, modifiers)
    _INPUTS = {
        'mouse': '_in_mouse',
        'wheel': '_in_wheel',
        'touch': '_in_touch',
        'key': '_in_key',
        'text': '_in_text',
        'backspace': '_in_backspace',
    }

    def __init__(self, deps: PanelDeps):
        self.deps = deps
        self._start_lock = asyncio.Lock()
        self._run: Optional[_Run] = None
        self._shutting_down = False
        self._tabs: dict = {}  # tab id -> Tab, in strip order
        self._page_sessions: dict = {}  # page session id -> tab id
        self._worker_sessions: set = set()
        self._active = ''
        self._viewer: Optional[Viewer] = None
        self._recent_brain = ''
        self._parked: list = []  # [(url, title)] that survive an idle stop
        self._parked_focus = 0
        self._ua_mode = 'desktop'
        self._screen = {'w': 1280, 'h': 800, 'dpr': 1, 'phone': False}
        self._color_scheme = 'dark'
        self._cast = _Cast()
        self._unwatched_since: Optional[float] = time.time()
        self._idle_watchdog: Optional[asyncio.Task] = None
        self._open_dialogs: dict = {}  # dialog id -> (tab id, session, payload)
        self._transfers: dict = {}  # guid -> {name, brain_root, cancelled?}
        # site -> {"id", "name"} of the vault sign-in it is linked to
        self._site_login: dict = {}
        # site -> "in" | "out": what this run's page loads showed
        self._site_state: dict = {}
        # site -> login id being signed in again (the Cookies page button)
        self._resign_ins: dict = {}
        self._parked_counter = 0
        self._waking_now = 0  # sleeping tabs being loaded; their slot is already counted
        self._opening_now = 0  # Naota's own Target.createTarget calls not answered yet
        self._nav_tasks: set = set()  # Page.navigate calls still running (_page_navigate)

    # ---- status ----

    @property
    def running(self) -> bool:
        return self._run is not None

    def tab_count(self) -> int:
        return len(self._tabs)

    def status(self) -> dict:
        on = enabled()
        kind = find_executable()[1] if on else 'missing'
        report = {
            'enabled': on,
            'executable_kind': kind,
            'running': self.running,
            'tabs': len(self._tabs),
            'max_tabs': max_tabs(),
            'idle_min': idle_minutes(),
            'viewer': self._viewer is not None,
            'mem_mb': tree_memory_mb(self._run.proc.pid) if self._run else None,
            'reason': '',
        }
        if not on:
            report['reason'] = localefmt.chu(
                'Trình duyệt đang tắt trên máy này (biến môi trường NAOTA_BROWSER=0).',
                'The browser is turned off on this machine (environment variable NAOTA_BROWSER=0).',
            )
        elif kind == 'missing':
            report['reason'] = missing_reason()
        return report

    # ---- viewers ----

    async def connect(self, viewer: Viewer) -> None:
        """A dashboard opened the page: start the browser when needed and take over from an earlier
        viewer."""
        previous = self._viewer
        if previous is not None and previous is not viewer:
            previous.send({'type': 'taken_over'})
            previous.close()
            self._cancel_input_reader(previous)
        self._viewer = viewer
        self._unwatched_since = None
        if viewer.brain_root:
            self._recent_brain = viewer.brain_root
        viewer.input_task = asyncio.create_task(self._drain_inputs(viewer))
        await self.ensure_started()
        if self._viewer is viewer:
            self._welcome(viewer)

    async def disconnect(self, viewer: Viewer) -> None:
        self._cancel_input_reader(viewer)
        if self._viewer is not viewer:
            return
        self._viewer = None
        self._unwatched_since = time.time()
        shown = self._tabs.get(self._active)
        if shown is not None and shown.casting and self._run:
            await self._end_stream(shown)

    def _cancel_input_reader(self, viewer: Viewer) -> None:
        reader = viewer.input_task
        if reader is not None:
            reader.cancel()
            viewer.input_task = None

    def _emit(self, obj) -> None:
        if self._viewer is not None:
            self._viewer.send(obj)

    def _welcome(self, viewer: Viewer) -> None:
        """Hello for a (re)started viewer, then the idle watchdog."""
        self._emit_hello(viewer)
        self._arm_idle_watchdog()

    def _emit_hello(self, viewer: Viewer) -> None:
        run = self._run
        viewer.send(
            {
                'type': 'hello',
                'tabs': [tab.public() for tab in self._tabs.values()],
                'active': self._active,
                'mode': self._ua_mode,
                'executable_kind': run.kind if run else '',
                'mem_mb': tree_memory_mb(run.proc.pid) if run else None,
                'max_tabs': max_tabs(),
                'idle_min': idle_minutes(),
            }
        )
        shown = self._tabs.get(self._active)
        if shown:
            viewer.send(self._nav_packet(shown))
            viewer.send(self._login_packet(shown))
        for _tab_id, _session, payload in self._open_dialogs.values():
            viewer.send(payload)

    # ---- starting and stopping the browser ----

    def _preflight(self) -> tuple:
        """(path, kind) of the browser to start, or a PanelError saying why it cannot start."""
        if not enabled():
            raise PanelError('disabled', self.status()['reason'])
        free = mem_available_mb()
        if _low_memory(free):
            raise PanelError(
                'low_memory',
                localefmt.chu(
                    f'Máy chỉ còn khoảng {free} MB RAM trống, chưa đủ để bật trình duyệt (cần '
                    f'{_MIN_FREE_MB} MB). Tắt bớt việc đang chạy rồi mở lại trang.',
                    f'Only about {free} MB of RAM is free, not enough to start the browser (it '
                    f'needs {_MIN_FREE_MB} MB). Stop something that is running, then open the '
                    'page again.',
                ),
            )
        found = find_executable()
        if not found[0]:
            raise PanelError('missing', missing_reason())
        return found

    async def ensure_started(self) -> None:
        async with self._start_lock:
            if self._run is not None:
                return
            binary, kind = self._preflight()
            self._run = await self._launch(binary, kind)
            print(f'{_TAG} started ({kind}, pid {self._run.proc.pid})', file=sys.stderr)
            asyncio.create_task(self._watch_exit(self._run))
            try:
                await self._preload_logins()
            except Exception as exc:  # noqa: BLE001 - browsing works without preloaded sign-ins
                print(f'{_TAG} preload failed: {type(exc).__name__}: {exc}', file=sys.stderr)
            await self._reopen_parked()

    async def _launch(self, path: str, kind: str) -> _Run:
        proc, profile, downloads, fds, job = await asyncio.to_thread(self._spawn, path)

        async def give_up(cause):
            return await self._failed_start(cause, proc, profile, downloads, job)

        try:
            if fds is not None:
                transport = cdp_client.PipeTransport(*fds)
                extra_ports = ()
            else:
                url, port = await self._wait_devtools(profile, proc)
                transport = cdp_client.WebSocketTransport(url)
                extra_ports = (port,)
        except Exception as exc:
            raise await give_up(exc) from exc
        conn = cdp_client.CdpConnection(transport, self._on_event)
        try:
            await conn.start()
            version = await conn.call('Browser.getVersion', timeout=15)
            created = await conn.call('Target.createBrowserContext', {'disposeOnDetach': True})
            context = created['browserContextId']
        except Exception as exc:
            await conn.close()
            raise await give_up(exc) from exc
        agents = user_agents(
            version.get('userAgent', ''), version.get('product', ''), platform.system().lower()
        )
        run = _Run(
            proc=proc,
            conn=conn,
            context=context,
            profile=profile,
            download_dir=downloads,
            kind=kind,
            agents=agents,
            extra_ports=extra_ports,
            job=job,
        )
        self._run = run
        quiet = conn.call_quiet
        await quiet('Target.setDiscoverTargets', {'discover': True})
        await quiet('Target.setAutoAttach', dict(_AUTO_ATTACH))
        await quiet(
            'Browser.setDownloadBehavior',
            {
                'behavior': 'allowAndName',
                'browserContextId': context,
                'downloadPath': str(downloads),
                'eventsEnabled': True,
            },
        )
        for permission in _DENIED:
            await quiet(
                'Browser.setPermission',
                {
                    'permission': {'name': permission},
                    'setting': 'denied',
                    'browserContextId': context,
                },
            )
        # The page the browser opened on start sits outside our private context: close it.
        listing = await quiet('Target.getTargets') or {}
        for target in listing.get('targetInfos', []):
            if target.get('type') == 'page' and target.get('browserContextId') != context:
                await quiet(_CLOSE_TARGET, {'targetId': target['targetId']})
        return run

    def _browser_flags(self, path: str, profile: Path) -> list:
        language = accept_language(self.deps.ui_lang()).split(',')[0]
        flags = [
            f'--user-data-dir={profile}',
            '--no-first-run',
            '--no-default-browser-check',
            '--disable-dev-shm-usage',
            '--disable-background-networking',
            '--disable-component-update',
            '--disable-sync',
            '--mute-audio',
            '--password-store=basic',
            '--use-mock-keychain',
            '--disable-blink-features=AutomationControlled',
            f'--lang={language}',
            '--window-size=1280,800',
        ]
        if not _is_headless_shell(path):
            flags.insert(0, '--headless=new')
        if sys.platform.startswith('linux'):
            flags.append('--no-sandbox')
        return flags

    def _spawn(self, path: str) -> tuple:
        """Start the browser process (blocking; run it in a thread). Returns (proc, profile,
        downloads, fds, job). fds is our end of the DevTools pipe, None on Windows where DevTools
        listens on a port; job is the Windows Job object holding the browser (None elsewhere, or
        when Windows refused one)."""
        home = Path(self.deps.state_dir()) / 'browser-panel'
        home.mkdir(parents=True, exist_ok=True)
        suffix = secrets.token_hex(6)
        profile = home / f'profile-{suffix}'
        downloads = home / f'downloads-{suffix}'
        for folder in (profile, downloads):
            folder.mkdir(mode=0o700)
        flags = self._browser_flags(path, profile)
        try:
            with open(profile / 'stderr.txt', 'wb') as log:
                if _windows():
                    proc, job = self._start_on_windows(path, flags, log)
                    fds = None
                else:
                    proc, fds = self._start_with_pipe(path, flags, log)
                    job = None
        except BaseException:
            for folder in (profile, downloads):
                shutil.rmtree(folder, ignore_errors=True)
            raise
        return proc, profile, downloads, fds, job

    @staticmethod
    def _start_on_windows(path: str, flags: list, log) -> tuple:
        """(proc, job): DevTools on a free port, the browser held in a Job object."""
        proc = subprocess.Popen(
            [path, *flags, '--remote-debugging-port=0', _BLANK],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log,
            creationflags=winproc.no_window() | winproc.CREATE_NEW_PROCESS_GROUP,
        )
        # Elsewhere the browser exits when its DevTools pipe closes, so it dies with a crashed
        # Naota. On Windows DevTools is a port that outlives Naota, and the browser would carry on
        # with every preloaded sign-in. The job ends it as soon as Naota's handle closes; its
        # helpers stay outside the job and exit once the browser is gone
        # (winproc.job_kill_on_close).
        job = winproc.job_kill_on_close(proc)
        if job is None:
            print(
                f'{_TAG} no Windows job object: the browser may outlive a crash of Naota',
                file=sys.stderr,
            )
        return proc, job

    @staticmethod
    def _start_with_pipe(path: str, flags: list, log) -> tuple:
        """(proc, our pipe ends): DevTools over a pipe, so no port is open. Our ends are closed
        again when the start fails; the child's ends are always closed here."""
        argv, child_r, child_w, ours_r, ours_w = cdp_client.pipe_launch_args(
            path, [*flags, '--remote-debugging-pipe', _BLANK]
        )
        try:
            try:
                proc = subprocess.Popen(
                    argv,
                    pass_fds=(child_r, child_w),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log,
                    start_new_session=True,
                    **winproc.kwargs_no_window(),
                )
            finally:
                os.close(child_r)
                os.close(child_w)
        except BaseException:
            for end in (ours_r, ours_w):
                with contextlib.suppress(OSError):
                    os.close(end)
            raise
        return proc, (ours_r, ours_w)

    async def _failed_start(
        self, e: Exception, proc: subprocess.Popen, profile: Path, downloads: Path, job: object
    ) -> PanelError:
        """Clean up after a failed start and word it for the owner, ending with the browser's
        stderr."""
        tail = await asyncio.to_thread(self._discard, proc, profile, downloads, job)
        cause = f'{type(e).__name__}: {e}'
        message = localefmt.chu(
            f'Không bật được trình duyệt ({cause}). {tail}',
            f'The browser did not start ({cause}). {tail}',
        )
        return PanelError('start_failed', message.strip())

    def _discard(
        self, proc: subprocess.Popen, profile: Path, downloads: Path, job: object = None
    ) -> str:
        """After a failed start: kill the browser, delete its folders and return the end of its
        stderr for the error message. Blocking; run it in a thread."""
        try:
            tail = (profile / 'stderr.txt').read_text('utf-8', 'replace')[-400:].strip()
        except OSError:
            tail = ''
        self._kill(proc)
        winproc.close_job(job)
        for folder in (profile, downloads):
            _rmtree_patiently(folder)
        return tail

    async def _wait_devtools(self, profile: Path, proc: subprocess.Popen) -> tuple:
        """Windows: wait for the browser to write its DevTools port and path to DevToolsActivePort.

        A first start on a fresh profile with an antivirus scanning each new file can take more
        than ten seconds (seen on a CI runner), so the wait runs on the clock, not a count of
        tries."""
        marker = profile / 'DevToolsActivePort'
        deadline = time.monotonic() + DEVTOOLS_WAIT_S
        while time.monotonic() < deadline:
            code = proc.poll()
            if code is not None:
                raise CdpError(
                    localefmt.chu(
                        f'trình duyệt tự tắt khi đang bật, mã {code}',
                        f'the browser exited while starting, code {code}',
                    )
                )
            with contextlib.suppress(OSError, ValueError):
                words = (await asyncio.to_thread(marker.read_text, 'ascii')).split()
                if len(words) >= 2:
                    port = int(words[0])
                    return f'ws://127.0.0.1:{port}{words[1]}', port
            await asyncio.sleep(0.1)
        raise CdpError(
            localefmt.chu(
                f'sau {DEVTOOLS_WAIT_S} giây trình duyệt vẫn chưa mở cổng DevTools, có thể trình '
                'diệt virus đang giữ nó',
                f'no DevTools port after {DEVTOOLS_WAIT_S} s, an antivirus may be holding the '
                'browser',
            )
        )

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        """Kill the browser with every helper it started. On POSIX the whole process group goes,
        even after the main process exited, since its zygote and renderers can outlive it
        briefly."""
        if os.name != 'nt':
            with contextlib.suppress(OSError, ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            return
        if proc.poll() is not None:
            return
        try:
            subprocess.run(
                ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                capture_output=True,
                timeout=10,
                **winproc.kwargs_no_window(),
            )
        except (OSError, subprocess.SubprocessError):
            with contextlib.suppress(OSError):
                proc.kill()

    async def _watch_exit(self, run: _Run) -> None:
        """The browser went away without stop(): tell the viewer and keep the tabs as sleepers."""
        await run.conn.closed.wait()
        if self._shutting_down or self._run is not run:
            return
        print(f'{_TAG} the browser exited unexpectedly', file=sys.stderr)
        self._park_tabs()
        await self._teardown(run)
        self._emit({'type': 'closed', 'reason': 'crashed'})

    def _park_tabs(self) -> None:
        worth_keeping = [tab for tab in self._tabs.values() if tab.url and tab.url != _BLANK]
        self._parked = [(tab.url, tab.title) for tab in worth_keeping][: max_tabs()]
        ids = [tab.id for tab in worth_keeping]
        self._parked_focus = ids.index(self._active) if self._active in ids else 0

    async def stop(self, reason: str = 'manual', save_back: bool = True) -> None:
        async with self._start_lock:
            run = self._run
            if run is None:
                return
            self._shutting_down = True
            try:
                if save_back:
                    await self._save_back_logged()
                self._park_tabs()
                await self._close_browser(run)
                await self._teardown(run)
            finally:
                self._shutting_down = False
            print(f'{_TAG} stopped ({reason})', file=sys.stderr)
            self._emit({'type': 'closed', 'reason': reason})

    async def _save_back_logged(self) -> None:
        """_save_back for a stop: a failure is logged, never allowed to keep the browser up."""
        try:
            await self._save_back()
        except Exception as exc:  # noqa: BLE001
            print(f'{_TAG} save back failed: {type(exc).__name__}: {exc}', file=sys.stderr)

    async def _close_browser(self, run: _Run) -> None:
        """Ask the browser to close; kill it when it has not exited three seconds later."""
        await run.conn.call_quiet('Browser.close', timeout=3)
        try:
            await asyncio.wait_for(asyncio.to_thread(run.proc.wait), 3)
        except asyncio.TimeoutError:
            self._kill(run.proc)

    async def _teardown(self, run: _Run) -> None:
        await run.conn.close()
        self._kill(run.proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            await asyncio.to_thread(run.proc.wait, 5)
        # Taken off the run before closing: a crash seen by _watch_exit and a stop may both tear
        # the same run down, and closing a handle number twice could close one Windows has reused
        # in between.
        job, run.job = run.job, None
        winproc.close_job(job)
        for folder in (run.profile, run.download_dir):
            await asyncio.to_thread(_rmtree_patiently, folder)
        if self._run is run:
            self._run = None
        for registry in (
            self._tabs,
            self._page_sessions,
            self._worker_sessions,
            self._open_dialogs,
            self._transfers,
            self._site_login,
            self._site_state,
            self._resign_ins,
        ):
            registry.clear()
        self._active = ''
        self._cast = _Cast()

    def cleanup_leftovers(self) -> None:
        """On server start: delete profiles left by a browser that died with an earlier server
        (spec 5.3)."""
        home = Path(self.deps.state_dir()) / 'browser-panel'
        with contextlib.suppress(OSError):
            for entry in home.iterdir():
                if entry.is_dir() and entry.name.startswith(('profile-', 'downloads-')):
                    shutil.rmtree(entry, ignore_errors=True)

    def _arm_idle_watchdog(self) -> None:
        watchdog = self._idle_watchdog
        if watchdog is None or watchdog.done():
            self._idle_watchdog = asyncio.create_task(self._idle_watch())

    async def _idle_watch(self) -> None:
        while True:
            await asyncio.sleep(20)
            if self._run is None:
                return
            if self._viewer is not None and not self._viewer.paused:
                self._unwatched_since = None
                continue
            if self._unwatched_since is None:
                self._unwatched_since = time.time()
            if time.time() - self._unwatched_since >= idle_minutes() * 60:
                await self.stop('idle')
                return

    # ---- tabs ----

    def _next_parked_id(self) -> str:
        self._parked_counter += 1
        return f's{self._parked_counter}'

    def _replace_in_strip(self, old_id: str, new_id: str, new_tab: Tab) -> None:
        """Put `new_tab` where `old_id` stood in the strip, keeping the order of the others."""
        strip = {}
        for tab_id, tab in self._tabs.items():
            if tab_id == old_id:
                strip[new_id] = new_tab
            else:
                strip[tab_id] = tab
        self._tabs = strip

    async def _reopen_parked(self) -> None:
        remembered, active_index = self._parked, self._parked_focus
        self._parked = []
        if not remembered:
            await self._open_tab(_BLANK)
            return
        ids = []
        for url, title in remembered:
            sleeper = Tab(id=self._next_parked_id(), url=url, title=title, sleeping=True)
            self._tabs[sleeper.id] = sleeper
            ids.append(sleeper.id)
        self._active = ids[min(active_index, len(ids) - 1)]
        await self._revive(self._tabs[self._active])

    async def _new_target_counted(self, url: str, counter: str) -> str:
        """Target.createTarget in our context, counted in `counter` while it is on its way."""
        run = self._run
        setattr(self, counter, getattr(self, counter) + 1)
        try:
            created = await run.conn.call(
                'Target.createTarget', {'url': url, 'browserContextId': run.context}
            )
        finally:
            setattr(self, counter, getattr(self, counter) - 1)
        return created['targetId']

    async def _open_tab(self, url: str, activate: bool = True) -> Optional[Tab]:
        if self._run is None:
            return None
        target_id = await self._new_target_counted(url, '_opening_now')
        tab = self._tabs.get(target_id)
        if tab is None:
            tab = self._tabs[target_id] = Tab(id=target_id, url=url)
        tab.own = True  # the attach event may have built the Tab already, as for a popup
        if activate:
            await self._show_tab(target_id)
        self._emit_tabs()
        return tab

    async def _revive(self, sleeper: Tab) -> None:
        """Load a sleeping tab: a real target takes its place in the strip."""
        if self._run is None:
            return
        target_id = await self._new_target_counted(sleeper.url or _BLANK, '_waking_now')
        live = self._tabs.pop(target_id, None) or Tab(id=target_id, url=sleeper.url)
        live.title = live.title or sleeper.title
        live.own = True
        self._replace_in_strip(sleeper.id, target_id, live)
        if target_id not in self._tabs:
            self._tabs[target_id] = live  # the sleeper was closed meanwhile: the live tab goes last
        if self._active == sleeper.id:
            self._active = ''
        await self._show_tab(target_id)
        self._emit_tabs()

    async def _show_tab(self, tab_id: str) -> None:
        tab = self._tabs.get(tab_id)
        if tab is None:
            return
        if tab.sleeping:
            self._active = tab_id
            await self._revive(tab)
            return
        previous = self._tabs.get(self._active)
        if previous is not None and previous is not tab and previous.casting:
            await self._end_stream(previous)
        self._active = tab_id
        if tab.session:
            await self._emulate(tab)
            await self._begin_stream(tab)
        self._emit(self._nav_packet(tab))
        self._emit(self._login_packet(tab))

    def _emit_tabs(self) -> None:
        listing = [tab.public() for tab in self._tabs.values()]
        self._emit({'type': 'tabs', 'list': listing, 'active': self._active})

    def _nav_packet(self, tab: Tab) -> dict:
        message = {'type': 'nav', 'tab': tab.id}
        for name in ('url', 'title', 'loading', 'can_back', 'can_forward', 'crashed'):
            message[name] = getattr(tab, name)
        message['secure'] = tab.url.startswith('https://')
        message['own'] = tab.own
        return message

    def _site_of_tab(self, tab: Optional[Tab]) -> str:
        if tab is None:
            return ''
        parsed = urlparse(tab.url or '')
        if parsed.scheme not in ('http', 'https'):
            return ''
        return login_vault.site_of(parsed.hostname or '')

    def _login_packet(self, tab: Tab) -> dict:
        site = self._site_of_tab(tab)
        return {'type': 'login', 'tab': tab.id, 'site': site, 'login': self._site_login.get(site)}

    def _emit_shown_state(self, tab: Tab) -> None:
        self._emit(self._nav_packet(tab))
        self._emit(self._login_packet(tab))

    async def _request_close(self, tab_id: str) -> None:
        tab = self._tabs.get(tab_id)
        if tab is None:
            return
        if not self._run or tab.sleeping:
            self._forget_tab(tab_id)
            return
        await self._run.conn.call_quiet(_CLOSE_TARGET, {'targetId': tab_id})

    def _drop_dialogs_of(self, tab_id: str) -> None:
        for dialog_id in [d for d, entry in self._open_dialogs.items() if entry[0] == tab_id]:
            self._open_dialogs.pop(dialog_id, None)

    def _forget_tab(self, tab_id: str) -> None:
        order = list(self._tabs)
        if tab_id not in order:
            return
        position = order.index(tab_id)
        tab = self._tabs.pop(tab_id)
        if tab.session:
            self._page_sessions.pop(tab.session, None)
        self._drop_dialogs_of(tab_id)
        if self._active == tab_id:
            self._active = ''
            remaining = list(self._tabs)
            if remaining:
                neighbour = remaining[min(position, len(remaining) - 1)]
                asyncio.ensure_future(self._show_tab(neighbour))
            elif self._run is not None and not self._shutting_down:
                asyncio.ensure_future(self._open_tab(_BLANK))
        self._emit_tabs()

    # ---- CDP events ----

    def _on_event(self, method: str, params: dict, session: str):
        handler = self._TARGET_EVENTS.get(method)
        if handler:
            return getattr(self, handler)(params, session)
        if method.startswith('Browser.download'):
            return self._on_download_event(method, params)
        tab_id = self._page_sessions.get(session)
        if tab_id is None:
            # A child session (worker, frame from another process): only the block list applies.
            if method == 'Fetch.requestPaused':
                return self._refuse_request(params, session)
            return None
        tab = self._tabs.get(tab_id)
        if tab is None:
            return None
        if method == 'Fetch.requestPaused':
            return self._refuse_request(params, session)
        handler = self._PAGE_EVENTS.get(method)
        return getattr(self, handler)(tab, params) if handler else None

    def _on_detached(self, params: dict, _session: str):
        detached = params.get('sessionId', '')
        self._worker_sessions.discard(detached)
        tab_id = self._page_sessions.pop(detached, None)
        if tab_id and tab_id in self._tabs:
            self._tabs[tab_id].session = ''

    def _on_info_changed(self, params: dict, _session: str):
        info = params.get('targetInfo') or {}
        tab = self._tabs.get(info.get('targetId', ''))
        if tab is None:
            return None
        before = (tab.url, tab.title)
        after = (info.get('url', tab.url), info.get('title', tab.title))
        tab.url = info.get('url') or tab.url
        tab.title = info.get('title') or ''
        if before != after:
            self._emit_tabs()
            if tab.id == self._active:
                self._emit_shown_state(tab)

    def _on_destroyed(self, params: dict, _session: str):
        if params.get('targetId') in self._tabs:
            self._forget_tab(params['targetId'])

    def _on_target_crashed(self, params: dict, _session: str):
        return self._mark_crashed(params.get('targetId', ''))

    def _on_renderer_crashed(self, tab: Tab, _params: dict):
        return self._mark_crashed(tab.id)

    def _set_loading(self, tab: Tab, params: dict, loading: bool):
        if params.get('frameId') != tab.id:
            return None
        tab.loading = loading
        shown = tab.id == self._active
        if shown:
            self._emit(self._nav_packet(tab))
        if not loading:
            self._emit_tabs()
            return self._page_loaded(tab)
        if shown:
            self._emit_tabs()

    def _on_load_started(self, tab: Tab, params: dict):
        return self._set_loading(tab, params, True)

    def _on_load_stopped(self, tab: Tab, params: dict):
        return self._set_loading(tab, params, False)

    def _on_same_document(self, tab: Tab, params: dict):
        if params.get('frameId') != tab.id:
            return None
        return self._sync_history(tab)

    def _on_navigated(self, tab: Tab, params: dict):
        frame = params.get('frame') or {}
        if not frame.get('parentId'):
            tab.url = frame.get('url') or tab.url
            tab.crashed = False

    def _on_dialog_closed(self, tab: Tab, _params: dict):
        self._drop_dialogs_of(tab.id)
        self._emit({'type': 'dialog_closed', 'tab': tab.id})

    def _mark_crashed(self, target_id: str):
        tab = self._tabs.get(target_id)
        if tab is None:
            return None
        tab.crashed = True
        tab.loading = tab.casting = False
        self._emit_tabs()
        if tab.id == self._active:
            self._emit(self._nav_packet(tab))

    async def _on_attached(self, params: dict, parent: str) -> None:
        """A new target waits for us before running a line (waitForDebuggerOnStart). The block list
        goes in first and is awaited; the rest is sent together with the go-ahead and awaited as one
        batch, because some commands (Page.enable on a popup) answer only once the page runs, so
        awaiting them one at a time would deadlock."""
        run = self._run
        session = params.get('sessionId', '')
        info = params.get('targetInfo') or {}
        if run is None or not session:
            return
        if info.get('type', '') == 'page' and not parent:
            await self._attach_page(run, session, info)
        else:
            await self._attach_child(run, session, info.get('type', ''))

    async def _attach_page(self, run: _Run, session: str, info: dict) -> None:
        quiet = run.conn.call_quiet
        target_id = info.get('targetId', '')
        if info.get('browserContextId') != run.context:
            await quiet(_RUN_WAITING, session=session)
            await quiet(_CLOSE_TARGET, {'targetId': target_id})
            return
        if target_id not in self._tabs and len(self._tabs) - self._waking_now >= max_tabs():
            # A popup or new tab opened by a page past the limit (spec 4.10).
            await quiet(_CLOSE_TARGET, {'targetId': target_id})
            self._emit(
                {'type': 'notice', 'code': 'tab_limit', 'message': self._too_many_tabs_text()}
            )
            return
        tab = self._tabs.get(target_id)
        if tab is None:
            # Naota's own new tab attaches before Target.createTarget answers, and its first nav
            # must already carry `own`, or the start page flickers. A page's window.open names its
            # opener.
            ours = bool(self._opening_now or self._waking_now) and not info.get('openerId')
            tab = Tab(
                id=target_id,
                url=info.get('url') or _BLANK,
                title=info.get('title') or '',
                own=ours,
            )
            self._tabs[target_id] = tab
        tab.session = session
        self._page_sessions[session] = target_id
        await quiet('Fetch.enable', {'patterns': self._block_list()}, session=session)
        await asyncio.gather(
            quiet('Target.setAutoAttach', dict(_AUTO_ATTACH), session=session),
            quiet('Page.enable', session=session),
            quiet('Inspector.enable', session=session),
            *self._emulation_calls(tab),
            quiet(_RUN_WAITING, session=session),
        )
        opened_by_page = not self._waking_now and not tab.own
        if target_id == self._active:
            await self._begin_stream(tab)
        elif opened_by_page:
            # A target=_blank link or window.open: show it. Naota's own new tab is shown by
            # _open_tab; showing it here too could pull the view back after a second New tab.
            await self._show_tab(target_id)
        self._emit_tabs()

    async def _attach_child(self, run: _Run, session: str, kind: str) -> None:
        """Frames from another process, workers, service workers: same block list, then run."""
        quiet = run.conn.call_quiet
        self._worker_sessions.add(session)
        await quiet('Fetch.enable', {'patterns': self._block_list()}, session=session)
        pending = [quiet('Target.setAutoAttach', dict(_AUTO_ATTACH), session=session)]
        if kind not in ('iframe', 'page'):
            agent = run.agents['mobile' if self._ua_mode == 'mobile' else 'desktop'][0]
            override = {'userAgent': agent, 'acceptLanguage': accept_language(self.deps.ui_lang())}
            pending.append(quiet('Network.setUserAgentOverride', override, session=session))
        pending.append(quiet(_RUN_WAITING, session=session))
        await asyncio.gather(*pending)

    def _block_list(self) -> list:
        extra = self._run.extra_ports if self._run else ()
        return block_patterns(self.deps.naota_port(), extra)

    async def _refuse_request(self, params: dict, session: str) -> None:
        if self._run is None:
            return
        refusal = {'requestId': params.get('requestId', ''), 'errorReason': 'BlockedByClient'}
        await self._run.conn.call_quiet('Fetch.failRequest', refusal, session=session)

    async def _page_loaded(self, tab: Tab) -> None:
        await self._sync_history(tab)
        # Titles set late by script: look again a moment later.
        later = lambda: asyncio.ensure_future(self._sync_history(tab))  # noqa: E731
        asyncio.get_running_loop().call_later(1.5, later)
        site = self._site_of_tab(tab)
        if site:
            # Spec 4.6: did this load show the site signed in? That decides whether the vault gets
            # this session back.
            if login_vault.looks_signed_out(tab.url, tab.title):
                self._site_state[site] = 'out'
            elif self._site_state.get(site) != 'out':
                self._site_state[site] = 'in'
        if tab.id == self._active:
            self._emit(self._login_packet(tab))

    async def _sync_history(self, tab: Tab) -> None:
        if self._run is None or not tab.session:
            return
        history = await self._run.conn.call_quiet('Page.getNavigationHistory', session=tab.session)
        if history:
            current = history.get('currentIndex', 0)
            entries = history.get('entries') or []
            tab.can_back = current > 0
            tab.can_forward = current < len(entries) - 1
            if entries and 0 <= current < len(entries):
                entry = entries[current]
                tab.url = entry.get('url') or tab.url
                # The history entry tracks document.title; Target.targetInfoChanged does not always.
                fresh_title = entry.get('title') or ''
                if fresh_title and fresh_title != tab.title:
                    tab.title = fresh_title
                    self._emit_tabs()
        if tab.id == self._active:
            self._emit(self._nav_packet(tab))

    def _on_dialog(self, tab: Tab, params: dict):
        dialog_id = secrets.token_hex(4)
        kind = params.get('type') or 'alert'
        if kind not in ('alert', 'confirm', 'prompt', 'beforeunload'):
            kind = 'alert'
        payload = {
            'type': 'dialog',
            'tab': tab.id,
            'id': dialog_id,
            'kind': kind,
            'message': str(params.get('message') or '')[:2000],
            'default_text': str(params.get('defaultPrompt') or '')[:2000],
        }
        self._open_dialogs[dialog_id] = (tab.id, tab.session, payload)
        self._emit(payload)

    # ---- screencast ----

    def _current_viewport(self) -> dict:
        size = self._screen
        return viewport_for(size['w'], size['h'], size['dpr'], self._ua_mode, size['phone'])

    async def _begin_stream(self, tab: Tab) -> None:
        viewer = self._viewer
        if self._run is None or not tab.session or viewer is None or viewer.paused:
            return
        page = self._current_viewport()
        scale = page['deviceScaleFactor']
        if tab.casting:
            await self._run.conn.call_quiet('Page.stopScreencast', session=tab.session)
        self._cast.pending = self._cast.held = None
        tab.casting = True
        settings = {
            'format': 'jpeg',
            'quality': self._cast.quality,
            'maxWidth': int(page['width'] * scale),
            'maxHeight': int(page['height'] * scale),
            'everyNthFrame': 1,
        }
        await self._run.conn.call_quiet('Page.startScreencast', settings, session=tab.session)

    async def _end_stream(self, tab: Tab) -> None:
        tab.casting = False
        self._cast.pending = self._cast.held = None
        if self._run is not None and tab.session:
            await self._run.conn.call_quiet('Page.stopScreencast', session=tab.session)

    def _ack_frame(self, frame_session, session: str):
        """The ack coroutine for one frame (Chromium waits for it before sending more)."""
        return self._run.conn.call_quiet(_FRAME_ACK, {'sessionId': frame_session}, session=session)

    def _on_frame(self, tab: Tab, params: dict):
        frame_session = params.get('sessionId')
        viewer = self._viewer
        if viewer is None or viewer.paused or tab.id != self._active:
            # Unwanted: ack it so Chromium is not left waiting, then end the stream.
            async def discard():
                if self._run is not None:
                    await self._ack_frame(frame_session, tab.session)
                if tab.casting and (viewer is None or tab.id != self._active):
                    await self._end_stream(tab)

            return discard()
        try:
            jpeg = base64.b64decode(params.get('data') or '')
        except ValueError:
            return None
        info = params.get('metadata') or {}
        header = {
            'tab': tab.id,
            'w': info.get('deviceWidth'),
            'h': info.get('deviceHeight'),
            'offset_top': info.get('offsetTop', 0),
            'scale': info.get('pageScaleFactor', 1),
        }
        flow = self._cast
        if flow.pending is None:
            self._ship_frame(viewer, header, jpeg, tab.session, frame_session)
            return None
        # One frame travels at a time; the newest waits here, replacing an older waiting one.
        # Chromium counts every frame until it is acked (two at most), so the replaced frame is
        # acked right away or the stream would stall for good.
        replaced = flow.held
        flow.held = (header, jpeg, tab.session, frame_session)
        if replaced is None or self._run is None:
            return None
        return self._ack_frame(replaced[3], replaced[2])

    def _ship_frame(
        self, viewer: Viewer, header: dict, jpeg: bytes, session: str, frame_sid
    ) -> None:
        flow = self._cast
        flow.seq += 1
        viewer.send(frame_packet({'seq': flow.seq, **header}, jpeg))
        flow.pending = (flow.seq, session, frame_sid, time.monotonic())

    async def _ack(self, seq) -> None:
        flow = self._cast
        out = flow.pending
        if out is None or out[0] != seq or self._run is None:
            return
        flow.pending = None
        took = time.monotonic() - out[3]
        flow.latency = took if not flow.latency else 0.8 * flow.latency + 0.2 * took
        await self._ack_frame(out[2], out[1])
        waiting, flow.held = flow.held, None
        if waiting is not None:
            viewer = self._viewer
            if viewer is not None and not viewer.paused and waiting[0]['tab'] == self._active:
                self._ship_frame(viewer, *waiting)
            else:
                await self._ack_frame(waiting[3], waiting[2])
        await self._adapt_quality(flow)

    async def _adapt_quality(self, flow: _Cast) -> None:
        """Fit the JPEG quality to the link (spec 5.5): slow acks lower it, fast ones raise it
        again, at most one step every five seconds."""
        moment = time.monotonic()
        if moment - flow.changed_at <= 5:
            return
        target = flow.quality
        if flow.latency > 0.4 and flow.quality > _QUALITY_FLOOR:
            target = max(_QUALITY_FLOOR, flow.quality - 10)
        elif flow.latency < 0.15 and flow.quality < _QUALITY_TOP:
            target = min(_QUALITY_TOP, flow.quality + 10)
        if target == flow.quality:
            return
        flow.quality, flow.changed_at = target, moment
        shown = self._tabs.get(self._active)
        if shown is not None:
            await self._begin_stream(shown)

    # ---- page size, mode and theme ----

    def _emulation_calls(self, tab: Tab) -> list:
        """Commands giving a tab the viewer's size, mode and theme; only what changed since last."""
        run = self._run
        if run is None or not tab.session:
            return []
        page = self._current_viewport()
        quiet, session = run.conn.call_quiet, tab.session
        pending = []
        signature = (
            page['width'],
            page['height'],
            page['deviceScaleFactor'],
            page['mobile'],
            self._color_scheme,
        )
        if tab.metrics != signature:
            tab.metrics = signature
            screen = {**page, 'screenWidth': page['width'], 'screenHeight': page['height']}
            touch = {'enabled': page['mobile'], 'maxTouchPoints': 5 if page['mobile'] else 1}
            scheme = 'light' if self._color_scheme == 'light' else 'dark'
            media = {'features': [{'name': 'prefers-color-scheme', 'value': scheme}]}
            pending.append(quiet('Emulation.setDeviceMetricsOverride', screen, session=session))
            pending.append(quiet('Emulation.setTouchEmulationEnabled', touch, session=session))
            pending.append(quiet('Emulation.setEmulatedMedia', media, session=session))
        if tab.mode != self._ua_mode:
            tab.mode = self._ua_mode
            phone = self._ua_mode == 'mobile'
            agent, hints = run.agents['mobile' if phone else 'desktop']
            override = {
                'userAgent': agent,
                'acceptLanguage': accept_language(self.deps.ui_lang()),
                'platform': 'Linux armv8l' if phone else '',
                'userAgentMetadata': hints,
            }
            pending.append(quiet('Emulation.setUserAgentOverride', override, session=session))
        return pending

    async def _emulate(self, tab: Tab) -> None:
        if self._run is None or not tab.session:
            return
        switched = bool(tab.mode) and tab.mode != self._ua_mode
        await asyncio.gather(*self._emulation_calls(tab))
        if switched and tab.url not in ('', _BLANK):
            # Sites choose their mobile or desktop layout from the user agent when serving the page.
            await self._run.conn.call_quiet('Page.reload', session=tab.session)

    # ---- sign-ins (spec 5.8) ----

    async def _preload_logins(self) -> None:
        vault = self.deps.vault()
        run = self._run
        if vault is None or run is None:
            return
        chosen = await asyncio.to_thread(vault.pick_per_site)
        jar = []
        for site, (row, cookies) in chosen.items():
            self._site_login[site] = {'id': row['id'], 'name': row['name']}
            # Only this site's cookies: the same sign-in may hold a site another sign-in was picked
            # for, and loading both would leave the later one in the browser under the wrong name.
            own_cookies = [c for c in cookies if login_vault.site_of(c.get('domain', '')) == site]
            jar.extend(login_vault.to_browser(own_cookies))
        if not jar:
            return
        try:
            await run.conn.call(
                'Storage.setCookies', {'cookies': jar, 'browserContextId': run.context}
            )
        except CdpError:
            # One malformed cookie fails the batch: load the others one at a time.
            for cookie in jar:
                await run.conn.call_quiet(
                    'Storage.setCookies', {'cookies': [cookie], 'browserContextId': run.context}
                )

    async def _context_cookies(self) -> list:
        run = self._run
        if run is None:
            return []
        answer = await run.conn.call('Storage.getCookies', {'browserContextId': run.context})
        return answer.get('cookies') or []

    async def _browser_cookies(self) -> list:
        """The context's cookies in the vault's shape."""
        return login_vault.from_browser(await self._context_cookies())

    async def save_back(self) -> int:
        async with self._start_lock:
            return await self._save_back()

    async def _save_back(self) -> int:
        """Before the browser stops: hand the vault the renewed session of every linked site the
        owner used signed in. A site not opened in this run, or last seen on its sign-in page, is
        left alone: the owner signed out or the session ended, and writing that over the vault
        would throw away a session the AI still relies on."""
        vault = self.deps.vault()
        if vault is None or self._run is None or not self._site_login:
            return 0
        sites_by_login: dict = {}
        for site, link in self._site_login.items():
            sites_by_login.setdefault(link['id'], set()).add(site)
        jar = None
        saved = 0
        for login_id, sites in sorted(sites_by_login.items()):
            # Every site of this sign-in loaded signed in, and none signed out.
            seen = {self._site_state.get(site) for site in sites}
            if 'out' in seen or 'in' not in seen:
                continue
            if jar is None:
                jar = await self._browser_cookies()
            # Only this sign-in's sites: another site in the jar may belong to a different account.
            relevant = [c for c in jar if login_vault.site_of(c['domain']) in sites]
            if not relevant or not await asyncio.to_thread(vault.store.get, login_id):
                continue
            if await asyncio.to_thread(vault.save_browser_cookies, login_id, relevant, sites):
                saved += 1
            else:
                print(
                    f'{_TAG} kept the stored copy of {login_id}: with its other sites it would '
                    'pass the cookie limit',
                    file=sys.stderr,
                )
        return saved

    def _target_tab(self, tab_id: str) -> Optional[Tab]:
        return self._tabs.get(tab_id) or self._tabs.get(self._active)

    async def save_preview(self, tab_id: str = '') -> dict:
        tab = self._target_tab(tab_id)
        site = self._site_of_tab(tab)
        if tab is None or self._run is None:
            raise _not_running()
        if not site:
            raise PanelError(
                'no_site',
                localefmt.chu(
                    'Mở một trang web trước rồi mới lưu đăng nhập.',
                    'Open a website first, then save the sign-in.',
                ),
            )
        per_site: dict = {}
        for cookie in await self._browser_cookies():
            owner = login_vault.site_of(cookie['domain'])
            per_site[owner] = per_site.get(owner, 0) + 1
        vault = self.deps.vault()
        matches = []
        if vault is not None:
            for row in await asyncio.to_thread(vault.store.list):
                domains = json.loads(row.get('domains') or '[]')
                row_sites = sorted({login_vault.site_of(domain) for domain in domains})
                if site in row_sites:
                    matches.append({'id': row['id'], 'name': row['name'], 'sites': row_sites})
        linked = self._resign_ins.get(site) or (self._site_login.get(site) or {}).get('id', '')
        ordered = sorted(per_site.items(), key=lambda pair: (pair[0] != site, pair[0]))
        sites = [{'site': name, 'count': n, 'checked': name == site} for name, n in ordered]
        if site not in per_site:
            sites.insert(0, {'site': site, 'count': 0, 'checked': True})
        selected = linked if any(match['id'] == linked for match in matches) else ''
        return {
            'site': site,
            'url': tab.url,
            'title': tab.title,
            'sites': sites,
            'matches': matches,
            'selected': selected,
            'encryption': _can_encrypt(),
        }

    async def save_login(
        self, tab_id: str, sites: list, login_id: str = '', name: str = ''
    ) -> dict:
        tab = self._target_tab(tab_id)
        site = self._site_of_tab(tab)
        vault = self.deps.vault()
        if vault is None or self._run is None or tab is None or not site:
            raise _not_running()
        picked = {str(s).strip().lower() for s in sites or [] if str(s).strip()}
        picked.add(site)
        cookies = [
            c for c in await self._browser_cookies() if login_vault.site_of(c['domain']) in picked
        ]
        if login_id:
            view = await asyncio.to_thread(vault.replace_from_cookies, login_id, cookies, picked)
        else:
            check_url = tab.url
            signed_out = login_vault.looks_signed_out(tab.url, tab.title)
            if signed_out or not tab.url.startswith(('https://', 'http://')):
                check_url = f'https://{site}/'
            view = await asyncio.to_thread(
                vault.create_from_cookies, name or site, cookies, check_url
            )
        for chosen_site in picked:
            self._site_login[chosen_site] = {'id': view['id'], 'name': view['name']}
            self._site_state[chosen_site] = 'in'
            self._resign_ins.pop(chosen_site, None)
        print(
            f'{_TAG} saved a sign-in ({len(cookies)} cookies, {len(picked)} sites)', file=sys.stderr
        )
        if self._active in self._tabs:
            self._emit(self._login_packet(self._tabs[self._active]))
        return view

    async def open_for_login(self, url: str, login_id: str, fresh: bool) -> None:
        """The Cookies page's "Sign in again in the Browser": drop that sign-in's cookies here and
        open its page."""
        vault = self.deps.vault()
        row = None
        if vault and login_id:
            row = await asyncio.to_thread(vault.store.get, login_id)
        domains = json.loads((row or {}).get('domains') or '[]')
        # Without an address or a test page, the sign-in's first site, so the button always opens
        # something.
        first_site = str(domains[0]).lstrip('.') if domains else ''
        wanted = url or (row or {}).get('test_url', '') or first_site
        target = normalize_address(wanted, search_template())
        if row and fresh and self._run is not None:
            await self._forget_sign_in(row, domains)
        if not target:
            return
        tab = self._tabs.get(self._active)
        if tab is not None and not tab.sleeping and tab.url in ('', _BLANK):
            await self._go_to(tab, target)
        elif len(self._tabs) < max_tabs():
            await self._open_tab(target)
        elif tab is not None:
            await self._go_to(tab, target)

    async def _forget_sign_in(self, row: dict, domains: list) -> None:
        """Clear one sign-in's cookies from the browser, keeping everything else."""
        run = self._run
        sites = {login_vault.site_of(domain) for domain in domains}
        others = [
            c
            for c in await self._browser_cookies()
            if login_vault.site_of(c['domain']) not in sites
        ]
        await run.conn.call('Storage.clearCookies', {'browserContextId': run.context})
        if others:
            await run.conn.call(
                'Storage.setCookies',
                {'cookies': login_vault.to_browser(others), 'browserContextId': run.context},
            )
        for site in sites:
            self._site_login.pop(site, None)
            self._site_state.pop(site, None)
            self._resign_ins[site] = row['id']

    # ---- downloads (spec 5.9) ----

    def _on_download_event(self, method: str, params: dict):
        guid = params.get('guid', '')
        if method == 'Browser.downloadWillBegin':
            viewer_root = self._viewer.brain_root if self._viewer else ''
            self._transfers[guid] = {
                'name': params.get('suggestedFilename') or 'download',
                'brain_root': viewer_root or self._recent_brain,
            }
            return None
        if method != 'Browser.downloadProgress' or guid not in self._transfers:
            return None
        entry = self._transfers[guid]
        state = params.get('state')
        size = max(params.get('totalBytes') or 0, params.get('receivedBytes') or 0)
        if state == 'inProgress' and size > max_download_bytes() and not entry.get('cancelled'):
            entry['cancelled'] = True
            self._emit(
                {
                    'type': 'download',
                    'name': entry['name'],
                    'size': int(size),
                    'state': 'too_big',
                    'limit_mb': max_download_bytes() // (1024 * 1024),
                }
            )
            if self._run is None:
                return None
            cancel = {'guid': guid, 'browserContextId': self._run.context}
            return self._run.conn.call_quiet('Browser.cancelDownload', cancel)
        if state == 'canceled':
            self._transfers.pop(guid, None)
            if not entry.get('cancelled'):
                self._emit(
                    {'type': 'download', 'name': entry['name'], 'size': 0, 'state': 'cancelled'}
                )
            return None
        if state == 'completed':
            self._transfers.pop(guid, None)
            return self._file_download(guid, entry)

    async def _file_download(self, guid: str, d: dict) -> None:
        run = self._run
        if run is None:
            return
        source = run.download_dir / guid
        brain_root = d.get('brain_root') or ''
        if not brain_root:
            return

        def file_it():
            day = browser_downloads.downloads_dir(brain_root) / localefmt.today_str()
            day.mkdir(parents=True, exist_ok=True)
            safe = browser_downloads.safe_name(d['name'])
            destination = browser_downloads.unique_path(day, safe)
            shutil.move(str(source), str(destination))
            return destination, destination.stat().st_size

        try:
            destination, size = await asyncio.to_thread(file_it)
        except OSError as exc:
            message = localefmt.chu(
                f'Không lưu được file tải về: {exc}', f'Could not save the download: {exc}'
            )
            self._emit({'type': 'error', 'code': 'download_failed', 'message': message})
            return
        relative = Path(os.path.relpath(destination, brain_root)).as_posix()
        self._emit(
            {
                'type': 'download',
                'name': destination.name,
                'size': size,
                'path': relative,
                'state': 'done',
            }
        )

    # ---- packets from the dashboard ----

    async def handle(self, viewer: Viewer, msg: dict) -> None:
        """One packet from the dashboard. Input is queued per viewer and kept in order; everything
        else runs at once, so answering a page dialog never waits behind a click it blocks."""
        if viewer is not self._viewer or not isinstance(msg, dict):
            return
        kind = msg.get('type')
        if kind in _INPUT_KINDS:
            if viewer.inputs.qsize() < 500:
                viewer.inputs.put_nowait(msg)
            return
        try:
            await self._dispatch_control(viewer, kind, msg)
        except PanelError as exc:
            viewer.send({'type': 'error', 'code': exc.code, 'message': str(exc)})
        except CdpError as exc:
            viewer.send({'type': 'error', 'code': 'cdp', 'message': str(exc)})

    async def _drain_inputs(self, viewer: Viewer) -> None:
        queue = viewer.inputs
        while True:
            msg = await queue.get()
            if _is_move(msg):
                # Moves pile up while a page is busy; only the latest matters.
                while not queue.empty() and _is_move(queue._queue[0]):  # noqa: SLF001 - peek
                    msg = queue.get_nowait()
            try:
                await self._dispatch_input(msg)
            except (CdpError, ValueError, TypeError, KeyError, OverflowError):
                continue  # a bad packet is dropped; the next one still goes through

    def _shown_live_tab(self) -> Optional[Tab]:
        tab = self._tabs.get(self._active)
        if tab is None or not tab.session or tab.sleeping:
            return None
        return tab

    async def _dispatch_input(self, msg: dict) -> None:
        tab = self._shown_live_tab()
        if tab is None or self._run is None:
            return
        handler = getattr(self, self._INPUTS[msg['type']])
        modifiers = _clamp_int(msg.get('mods'), 0, 15)
        await handler(self._run.conn, tab.session, tab, msg, modifiers)

    async def _in_mouse(self, conn, session, tab, msg, modifiers) -> None:
        x, y = _pointer(msg.get('x')), _pointer(msg.get('y'))
        button = msg.get('button') if msg.get('button') in _BUTTON_MASK else 'left'
        action = _MOUSE_ACTIONS.get(msg.get('kind'))
        if not action:
            return
        held = bool(msg.get('pressed'))
        moving = action == 'mouseMoved'
        event = {'type': action, 'x': x, 'y': y, 'modifiers': modifiers}
        if moving:
            event['button'] = button if held else 'none'
        else:
            event['button'] = button
        event['buttons'] = _BUTTON_MASK[button] if held or action == 'mousePressed' else 0
        event['clickCount'] = 0 if moving else _clamp_int(msg.get('clicks'), 1, 3)
        await conn.call('Input.dispatchMouseEvent', event, session=session, timeout=5)
        if action == 'mouseReleased':
            await self._tell_focus(tab)

    async def _in_wheel(self, conn, session, tab, msg, modifiers) -> None:
        event = {
            'type': 'mouseWheel',
            'x': _pointer(msg.get('x')),
            'y': _pointer(msg.get('y')),
            'deltaX': _wheel_step(msg.get('dx')),
            'deltaY': _wheel_step(msg.get('dy')),
            'modifiers': modifiers,
        }
        await conn.call('Input.dispatchMouseEvent', event, session=session, timeout=5)

    async def _in_touch(self, conn, session, tab, msg, modifiers) -> None:
        action = _TOUCH_ACTIONS.get(msg.get('kind'))
        if not action:
            return
        points = [
            {'x': _pointer(point.get('x')), 'y': _pointer(point.get('y'))}
            for point in (msg.get('points') or [])[:5]
            if isinstance(point, dict)
        ]
        ending = action == 'touchEnd'
        event = {'type': action, 'touchPoints': [] if ending else points, 'modifiers': modifiers}
        await conn.call('Input.dispatchTouchEvent', event, session=session, timeout=5)
        if ending:
            await self._tell_focus(tab)

    async def _in_key(self, conn, session, tab, msg, modifiers) -> None:
        action = _KEY_ACTIONS.get(msg.get('kind'))
        key = str(msg.get('key') or '')[:40]
        if not action or not key:
            return
        key_code = _clamp_int(msg.get('key_code'), 0, 255)
        event = {
            'type': action,
            'key': key,
            'code': str(msg.get('code') or '')[:40],
            'modifiers': modifiers,
            'windowsVirtualKeyCode': key_code,
            'nativeVirtualKeyCode': key_code,
        }
        asked = msg.get('commands')
        commands = [c for c in asked if c in _EDIT_COMMANDS] if isinstance(asked, list) else []
        if commands:
            event['commands'] = commands
        if action == 'keyDown':
            # Enter (with Shift at most) types a line break; any other key goes in raw.
            if key == 'Enter' and not modifiers & ~8:
                event['text'] = event['unmodifiedText'] = '\r'
            else:
                event['type'] = 'rawKeyDown'
        await conn.call('Input.dispatchKeyEvent', event, session=session, timeout=5)

    async def _in_text(self, conn, session, tab, msg, modifiers) -> None:
        text = str(msg.get('text') or '')[:_TEXT_MAX]
        if text:
            await conn.call('Input.insertText', {'text': text}, session=session, timeout=5)

    async def _in_backspace(self, conn, session, tab, msg, modifiers) -> None:
        presses = _clamp_int(msg.get('count'), 1, _BACKSPACE_MAX)
        for _ in range(presses):
            for phase in ('rawKeyDown', 'keyUp'):
                event = {
                    'type': phase,
                    'key': 'Backspace',
                    'code': 'Backspace',
                    'windowsVirtualKeyCode': 8,
                    'nativeVirtualKeyCode': 8,
                }
                await conn.call('Input.dispatchKeyEvent', event, session=session, timeout=5)

    async def _tell_focus(self, tab: Tab) -> None:
        """Phones: after a tap, tell the dashboard whether a text field has focus, so it can bring
        up the keyboard."""
        if self._run is None:
            return
        await asyncio.sleep(0.05)
        answer = await self._run.conn.call_quiet(
            'Runtime.evaluate',
            {'expression': _FOCUS_JS, 'returnByValue': True},
            session=tab.session,
            timeout=3,
        )
        editable = ((answer or {}).get('result') or {}).get('value')
        self._emit({'type': 'focus_editable', 'editable': bool(editable)})

    async def _dispatch_control(self, viewer: Viewer, kind: str, msg: dict) -> None:
        handler = self._ANY_TIME.get(kind)
        if handler:
            await getattr(self, handler)(viewer, msg)
            return
        if self._run is None:
            raise _not_running()
        handler = self._WHILE_RUNNING.get(kind)
        if handler:
            await getattr(self, handler)(viewer, msg, self._tabs.get(self._active))

    async def _do_ack(self, viewer: Viewer, msg: dict) -> None:
        await self._ack(msg.get('seq'))

    async def _do_pause(self, viewer: Viewer, msg: dict) -> None:
        viewer.paused = True
        self._unwatched_since = time.time()
        shown = self._tabs.get(self._active)
        if shown is not None and shown.casting:
            await self._end_stream(shown)

    async def _do_resume(self, viewer: Viewer, msg: dict) -> None:
        viewer.paused = False
        self._unwatched_since = None
        if self._run is None:
            await self.ensure_started()
            self._welcome(viewer)
            return
        tab = self._shown_live_tab()
        if tab is not None:
            await self._begin_stream(tab)

    async def _do_resize(self, viewer: Viewer, msg: dict) -> None:
        self._screen = {
            'w': msg.get('w'),
            'h': msg.get('h'),
            'dpr': msg.get('dpr') or 1,
            'phone': bool(msg.get('phone')),
        }
        self._ua_mode = 'mobile' if msg.get('mode') == 'mobile' else 'desktop'
        self._color_scheme = 'light' if msg.get('theme') == 'light' else 'dark'
        tab = self._shown_live_tab()
        if tab is not None:
            await self._emulate(tab)
            await self._begin_stream(tab)

    async def _do_start(self, viewer: Viewer, msg: dict) -> None:
        await self.ensure_started()
        self._welcome(viewer)

    async def _do_navigate(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        url = normalize_address(msg.get('url'), search_template())
        if not url:
            raise PanelError(
                'bad_url',
                localefmt.chu(
                    'Chỉ mở được địa chỉ web (http, https).',
                    'Only web addresses (http, https) can be opened.',
                ),
            )
        if tab is None:
            await self._open_tab(url)
        else:
            await self._go_to(tab, url)

    async def _do_history(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        if tab is None or not tab.session:
            return
        conn = self._run.conn
        history = await conn.call('Page.getNavigationHistory', session=tab.session)
        step = -1 if msg.get('type') == 'back' else 1
        position = history.get('currentIndex', 0) + step
        entries = history.get('entries') or []
        if 0 <= position < len(entries):
            entry_id = entries[position]['id']
            await conn.call(
                'Page.navigateToHistoryEntry', {'entryId': entry_id}, session=tab.session
            )

    async def _do_reload(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        if tab is None:
            return
        if tab.session and not tab.crashed:
            await self._run.conn.call('Page.reload', session=tab.session)
        else:
            await self._reopen_crashed(tab)

    async def _do_stop_loading(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        if tab is not None and tab.session:
            await self._run.conn.call_quiet('Page.stopLoading', session=tab.session)

    async def _do_tab_new(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        if len(self._tabs) >= max_tabs():
            raise PanelError('tab_limit', self._too_many_tabs_text())
        free = mem_available_mb()
        if _low_memory(free):
            raise PanelError(
                'low_memory',
                localefmt.chu(
                    f'Máy chỉ còn khoảng {free} MB RAM trống, không mở thêm tab.',
                    f'Only about {free} MB of RAM is free; no new tab.',
                ),
            )
        address = normalize_address(msg.get('url') or _BLANK, search_template())
        await self._open_tab(address or _BLANK)

    async def _do_tab_close(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        await self._request_close(str(msg.get('tab') or ''))

    async def _do_tab_switch(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        wanted = str(msg.get('tab') or '')
        if wanted != self._active and wanted in self._tabs:
            await self._show_tab(wanted)
            self._emit_tabs()

    async def _do_dialog_answer(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        entry = self._open_dialogs.pop(str(msg.get('id') or ''), None)
        if entry is None:
            return
        answer = {
            'accept': bool(msg.get('accept')),
            'promptText': str(msg.get('text') or '')[:_TEXT_MAX],
        }
        await self._run.conn.call_quiet('Page.handleJavaScriptDialog', answer, session=entry[1])

    async def _do_copy(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        if tab is None or not tab.session:
            return
        answer = await self._run.conn.call_quiet(
            'Runtime.evaluate',
            {'expression': _SELECTION_JS, 'returnByValue': True},
            session=tab.session,
        )
        picked = ((answer or {}).get('result') or {}).get('value') or ''
        viewer.send({'type': 'copy', 'text': str(picked)[:_COPY_MAX]})

    async def _do_open(self, viewer: Viewer, msg: dict, tab: Optional[Tab]) -> None:
        await self.open_for_login(
            str(msg.get('url') or '')[:MAX_URL],
            str(msg.get('login_id') or ''),
            bool(msg.get('fresh')),
        )

    async def _go_to(self, tab: Tab, url: str) -> None:
        if tab.sleeping:
            tab.url = url
            await self._revive(tab)
            return
        if not tab.session:
            return
        tab.crashed = False
        # Page.navigate answers only when the site responds. Awaited here it would hold the viewer's
        # packets (frame acks, Stop, tab switches, dialog answers) behind a slow site, so it runs
        # on its own.
        call = asyncio.create_task(self._page_navigate(tab.session, url))
        self._nav_tasks.add(call)
        call.add_done_callback(self._nav_tasks.discard)

    async def _page_navigate(self, session: str, url: str) -> None:
        run = self._run
        if run is None:
            return
        try:
            answer = await run.conn.call('Page.navigate', {'url': url}, session=session)
        except CdpError:
            # The tab closed or the site never answered; the page's loading state says enough.
            return
        failure = str(answer.get('errorText') or '')
        if failure and failure != 'net::ERR_ABORTED':
            message = localefmt.chu(
                f'Không mở được trang ({failure}).', f'The page did not open ({failure}).'
            )
            self._emit({'type': 'notice', 'code': 'nav_error', 'message': message})

    async def _reopen_crashed(self, tab: Tab) -> None:
        """A tab whose renderer died: reopen its address in a fresh target at the same spot."""
        sleeper = Tab(
            id=self._next_parked_id(), url=tab.url or _BLANK, title=tab.title, sleeping=True
        )
        # Swap first, close afterwards, so the close event finds nothing left to drop.
        self._replace_in_strip(tab.id, sleeper.id, sleeper)
        if tab.session:
            self._page_sessions.pop(tab.session, None)
        self._active = sleeper.id
        await self._run.conn.call_quiet(_CLOSE_TARGET, {'targetId': tab.id})
        await self._revive(sleeper)

    def _too_many_tabs_text(self) -> str:
        limit = max_tabs()
        return localefmt.chu(
            f'Đã đủ {limit} tab, đóng bớt rồi mở lại.',
            f'{limit} tabs are open, the most allowed. Close one, then try again.',
        )


_MOUSE_ACTIONS = {'down': 'mousePressed', 'up': 'mouseReleased', 'move': 'mouseMoved'}
_TOUCH_ACTIONS = {'start': 'touchStart', 'move': 'touchMove', 'end': 'touchEnd'}
_KEY_ACTIONS = {'down': 'keyDown', 'up': 'keyUp'}


def _is_move(msg: dict) -> bool:
    return msg.get('type') == 'mouse' and msg.get('kind') == 'move'


def _can_encrypt() -> bool:
    try:
        import secrets_store

        return bool(secrets_store.encryption_available())
    except Exception:  # noqa: BLE001
        return False


def _clamp_int(value, low: int, high: int) -> int:
    """`value` as an int clamped to [low, high]; `low` when it is not a number."""
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):  # 1e999 in a packet parses as infinity
        return low
    return min(high, max(low, number))


def _pointer(value) -> float:
    """A pointer coordinate; ValueError for anything that is not a number in 0..20000."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError('coordinate') from None
    if number < 0 or number > 20000 or number != number:
        raise ValueError('coordinate out of range')
    return number


def _wheel_step(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(-5000.0, min(5000.0, number))


# Both page scripts start from the element that really holds focus, walking down through open
# shadow roots, so typing inside a web component is seen too.
_DEEP_FOCUS = """
  let el = document.activeElement;
  while (el && el.shadowRoot && el.shadowRoot.activeElement) el = el.shadowRoot.activeElement;
"""

# Does that element take typing? A frame from another site answers only through its own session,
# so a focused <iframe> counts as "maybe" and the keyboard comes up.
_FOCUS_JS = (
    '(() => {'
    + _DEEP_FOCUS
    + """
  if (!el) return false;
  const tag = el.tagName;
  if (el.isContentEditable || tag === 'TEXTAREA' || tag === 'IFRAME') return true;
  if (tag !== 'INPUT') return false;
  const notText = ['button', 'checkbox', 'radio', 'submit', 'reset', 'file', 'image', 'range',
                   'color', 'hidden'];
  return !notText.includes((el.type || 'text').toLowerCase());
})()"""
)

# The owner's selection: the selected part of a text field (never a password field), else whatever
# is selected on the page.
_SELECTION_JS = (
    '(() => {'
    + _DEEP_FOCUS
    + """
  const field = el && (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT');
  if (field && (el.type || '').toLowerCase() !== 'password' && typeof el.selectionStart === 'number'
      && el.selectionEnd > el.selectionStart) {
    return el.value.slice(el.selectionStart, el.selectionEnd);
  }
  return String(window.getSelection() || '');
})()"""
)


PANEL: Optional[BrowserPanel] = None


def current() -> Optional[BrowserPanel]:
    return PANEL
