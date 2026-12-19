"""Look up the newest published version of an npm package for the Models page.

Claude Code and Codex decide which models Naota can list: a CLI a few weeks old does not know
the newest models, so its card shows "0 model" or misses the latest one. The cards used to
update blind, on a daily run or a button press, with no idea whether anything newer existed.
Asking the npm registry for the `latest` tag lets a card say "version X is out" and lets the
Models page update as soon as it opens instead of a day later.

Answers are kept for a few minutes, so reopening the page repeatedly costs one request. A
failed request (offline machine, a proxy) yields "" and the card just shows no new-version
line."""

import json
import re
import threading
import time
from urllib.parse import quote
from urllib.request import Request, urlopen
from dataclasses import dataclass

REGISTRY = 'https://registry.npmjs.org'
CACHE_S = 600  # ten minutes for a version that was found
FAIL_CACHE_S = 120  # two minutes after a failed lookup
TIMEOUT_S = 6  # seconds allowed for one registry request
# Plain releases only; the `latest` tag never names a pre-release.
_RELEASE = re.compile(r'^\d+\.\d+\.\d+$')
_HEADERS = {'Accept': 'application/json', 'User-Agent': 'naota'}


@dataclass(frozen=True)
class _Answer:
    version: str
    asked_at: float

    def still_good(self, moment: float) -> bool:
        # A failed lookup is retried sooner than a successful one is refreshed.
        lifetime = CACHE_S if self.version else FAIL_CACHE_S
        return moment - self.asked_at < lifetime


_answers: dict[str, _Answer] = {}
_guard = threading.Lock()


def _fetch(name: str) -> str:
    address = REGISTRY + '/' + quote(name, safe='@') + '/latest'
    request = Request(address, headers=_HEADERS)
    # Fixed https host and package names of our own, hence the S310 waiver.
    with urlopen(request, timeout=TIMEOUT_S) as response:  # noqa: S310
        body = json.loads(response.read().decode('utf-8') or '{}')
    found = str((body or {}).get('version') or '').strip()
    return found if _RELEASE.match(found) else ''


def latest(package: str, fresh: bool = False, now: float | None = None) -> str:
    """The `latest` npm version of `package`, or "" when it cannot be read. Never raises."""
    moment = time.time() if now is None else now
    if not fresh:
        with _guard:
            kept = _answers.get(package)
        if kept is not None and kept.still_good(moment):
            return kept.version
    try:
        version = _fetch(package)
    except Exception:  # noqa: BLE001 - offline, a proxy or an odd reply: no new-version line
        version = ''
    with _guard:
        _answers[package] = _Answer(version, moment)
    return version


def forget(package: str):
    """Drop the kept answer, so the next look (for example after an update) asks again."""
    with _guard:
        _answers.pop(package, None)
