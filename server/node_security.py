"""Tell the owner when this machine's Node.js lacks the latest Node.js security release.

Claude Code, Codex and every MCP server started through npx run on the machine's own Node.js, so one Node.js
flaw reaches them all. The Docker image pins a patched release. A native or Windows install runs whatever Node.js
the owner set up, and Naota cannot upgrade that itself (it needs sudo, Homebrew or winget). This module therefore
compares ``node --version`` with the first patched release of each supported line and produces ONE News item
explaining what to do.

At the next Node.js security release, change ``PATCHED``, the ``ADVISORY_*`` values and the Dockerfile pin in one
go (tests/python/test_node_security.py checks that they agree).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time

import localefmt
from winproc import kwargs_no_window

# The Node.js security release of 2026-10-21 fixed 10 CVEs, including CVE-2026-111497 (an out-of-bounds write in
# the Brotli decoder, reachable for remote code execution through fetch() and zlib).
ADVISORY_ID = 'security-nodejs-2026-10'
ADVISORY_DATE = '2026-10-21'
ADVISORY_URL = 'https://nodejs.org/en/blog/vulnerability/october-2026-security-releases'

# The first patched release on each line that is still supported. Older majors, and odd (non-LTS) majors below
# the newest known line, are end of life and receive no fix.
PATCHED = {22: (22, 23, 4), 24: (24, 22, 1), 26: (26, 12, 1)}

_RECHECK_AFTER_S = 600
_seen = {'checked_at': 0.0, 'version': None}
_VERSION_TEXT = re.compile(r'v?(\d+)\.(\d+)\.(\d+)')

# how to fix it, per install kind: (Vietnamese, English); anything not listed uses the native advice
_FIX_ADVICE = {
    'docker': (
        'Cập nhật Naota lên bản mới nhất (trang Cài đặt, mục Cập nhật, hoặc chạy ./update.sh trên VPS). '
        'Ảnh Docker mới đã có Node.js 22.23.4.',
        'Update Naota to the latest version (Settings, Updates, or ./update.sh on the VPS). '
        'The new Docker image ships Node.js 22.23.4.',
    ),
    'windows': (
        'Mở PowerShell và chạy: winget upgrade OpenJS.NodeJS.LTS (hoặc tải bản LTS ở nodejs.org). '
        'Xong thì khởi động lại Naota.',
        'Open PowerShell and run: winget upgrade OpenJS.NodeJS.LTS (or download the LTS from nodejs.org). '
        'Then restart Naota.',
    ),
    'native': (
        'Cài Node.js 22.23.4, 24.22.1, 26.12.1 hoặc mới hơn, ví dụ: brew upgrade node (Mac), '
        'sudo apt-get install --only-upgrade nodejs (Ubuntu dùng NodeSource), nvm install 22 (nvm). '
        'Hoặc chạy lại install.sh. Xong thì khởi động lại Naota.',
        'Install Node.js 22.23.4, 24.22.1, 26.12.1 or newer, for example: brew upgrade node (Mac), '
        'sudo apt-get install --only-upgrade nodejs (Ubuntu with NodeSource), nvm install 22 (nvm). '
        'Or run install.sh again. Then restart Naota.',
    ),
}
# the summary line per status, with {v} for the installed version
_SUMMARIES = {
    'eol': (
        'Máy đang chạy Node.js {v}. Dòng này đã hết hỗ trợ nên không có bản vá cho 10 lỗ hổng '
        'công bố ngày 21/10/2026, trong đó có lỗi Brotli cho phép chạy mã từ xa.',
        'This machine runs Node.js {v}. That line is end of life and gets no fix for the 10 '
        'vulnerabilities published on 2026-10-21, including a Brotli flaw that allows remote code execution.',
    ),
    'outdated': (
        'Máy đang chạy Node.js {v}, chưa có bản vá ngày 21/10/2026 cho 10 lỗ hổng, trong đó có '
        'lỗi Brotli cho phép chạy mã từ xa.',
        'This machine runs Node.js {v}, without the 2026-10-21 fix for 10 vulnerabilities, '
        'including a Brotli flaw that allows remote code execution.',
    ),
}
_WHO_USES_IT = (
    'Claude Code, Codex và các MCP chạy bằng npx đều dùng Node.js này. ',
    'Claude Code, Codex and npx-based MCP servers all run on this Node.js. ',
)


def parse_version(text: str):
    """The numbers of a Node.js version line, so 'v22.12.0' gives (22, 12, 0); None for any other text."""
    found = _VERSION_TEXT.search(str(text or ''))
    if found is None:
        return None
    return tuple(map(int, found.groups()))


def classify(version) -> str:
    """'ok', 'outdated' (a supported line missing the patch) or 'eol' (a line that gets no fix)."""
    if not version or version[0] > max(PATCHED):
        return 'ok'
    floor = PATCHED.get(version[0])
    if floor is None:
        return 'eol'
    return 'outdated' if tuple(version) < floor else 'ok'


def _ask_node():
    executable = shutil.which('node')
    if not executable:
        return None
    try:
        answer = subprocess.run(
            [executable, '--version'],
            capture_output=True,
            text=True,
            timeout=5,
            **kwargs_no_window(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_version(answer.stdout)


def node_version():
    """The version of the ``node`` on PATH, remembered for 10 minutes; None when Node.js is missing or silent.

    It runs a subprocess, so the event loop must call it through asyncio.to_thread."""
    now = time.monotonic()
    checked_at = _seen['checked_at']
    if checked_at and now - checked_at < _RECHECK_AFTER_S:
        return _seen['version']
    version = _ask_node()
    _seen.update(checked_at=now, version=version)
    return version


def _fix_steps(mode: str) -> str:
    vi, en = _FIX_ADVICE.get(mode, _FIX_ADVICE['native'])
    return localefmt.chu(vi, en)


def notice(version, mode: str):
    """The News item for this machine, or None when its Node.js is patched or not installed."""
    status = classify(version)
    if status == 'ok':
        return None
    label = 'v' + '.'.join(map(str, version))
    summary_vi, summary_en = _SUMMARIES[status]
    return {
        'id': f'{ADVISORY_ID}:{label}',
        'kind': 'security',
        'title': localefmt.chu(
            'Node.js trên máy cần cập nhật bản vá bảo mật',
            'Node.js on this machine needs a security update',
        ),
        'summary': localefmt.chu(summary_vi, summary_en, v=label),
        'body': localefmt.chu(*_WHO_USES_IT) + _fix_steps(mode),
        'published_at': ADVISORY_DATE,
        'expires_at': '',
        'priority': 'high',
        'cta': {
            'label': localefmt.chu('Xem thông báo của Node.js →', 'Read the Node.js advisory →'),
            'url': ADVISORY_URL,
        },
    }
