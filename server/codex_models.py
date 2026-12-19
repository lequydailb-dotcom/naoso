"""The live model list, asked of the Codex CLI itself.

`codex app-server` is the stable interface Codex clients use to build their model picker. Asking it
``model/list`` lets Naota notice new models, the current default, and models that were hidden or
deprecated, without pinning any model version in the source."""

from __future__ import annotations

import itertools
import json
import os
import queue
import subprocess
import threading
import time
from contextlib import suppress
from typing import Any

import claude_cli
from claude_cli import codex_env, find_codex_cli


def _no_window() -> int:
    if os.name == 'nt':
        return subprocess.CREATE_NO_WINDOW
    return 0


# The effort ladder each Codex model accepts, as Codex itself declares it in `model/list`. Held in
# memory and refreshed on every successful `list_models`.
# Why remember instead of asking when needed: `list_models` starts a `codex app-server` process and
# takes a few seconds, which must never sit on the chat path. In exchange every way of reading the
# model list (the Models page, the model picker, /provider/models) goes through here, so on a
# running server this table is nearly always filled. Until it is, `efforts_for` returns nothing and
# the caller passes NO effort: the chat turn runs on Codex's default, exactly as before, and still
# works.
_EFFORTS: dict[str, list] = {}

# Each time Codex fetches its model list it writes the same ladders to `models_cache.json` in its
# home. That file is the fallback, so the ladder is known right after Naota restarts and before
# anything asks `model/list` again (a bot set to "xhigh" used to run at Codex's default meanwhile).
# It is parsed again only when the file changes.
_CACHE_FILE = 'models_cache.json'
_DISK_GUARD = threading.Lock()
_disk_ladders: dict = {'key': None, 'efforts': {}}


def _distinct_levels(entries) -> list:
    found = []
    for entry in entries or []:
        raw = entry.get('effort') if isinstance(entry, dict) else entry
        name = str(raw or '').strip()
        if name and name not in found:
            found.append(name)
    return found


def _parse_cache(cache_path) -> dict:
    """Ladders by model slug from one cache file. Raises on a file that cannot be read."""
    with open(cache_path, encoding='utf-8') as handle:
        content = json.load(handle)
    listed = content.get('models') if isinstance(content, dict) else None
    ladders: dict = {}
    for entry in listed or []:
        if isinstance(entry, dict):
            slug = str(entry.get('slug') or '').strip()
            ladder = _distinct_levels(entry.get('supported_reasoning_levels'))
            if slug and ladder:
                ladders[slug] = ladder
    return ladders


def _disk_efforts() -> dict:
    """{model slug: [effort, ...]} read from Codex's own model cache; {} when the file is missing
    or unreadable. Never raises."""
    stamp = None
    with suppress(Exception):  # Codex never ran here yet, or there is no home folder
        cache_path = claude_cli._codex_home() / _CACHE_FILE
        info = cache_path.stat()
        stamp = (str(cache_path), info.st_mtime_ns, info.st_size)
    if stamp is None:
        return {}
    with _DISK_GUARD:
        if _disk_ladders['key'] == stamp:
            return _disk_ladders['efforts']
    # A half-written or reshaped file gives no ladder, as before the cache existed.
    ladders: dict = {}
    with suppress(Exception):
        ladders = _parse_cache(cache_path)
    with _DISK_GUARD:
        _disk_ladders.update(key=stamp, efforts=ladders)
    return ladders


def _clean(model) -> str:
    return str(model or '').strip()


def efforts_for(model: str) -> list:
    """The effort levels this model accepts, in Codex's own words. [] means not known yet.

    The live `model/list` answer comes first, then Codex's own model cache when the live list has
    not run since the restart."""
    name = _clean(model)
    known = (_EFFORTS.get(name) or _disk_efforts().get(name)) if name else None
    return list(known or [])


_TIERS: dict[str, list] = {}


def tiers_for(model: str) -> list:
    """The service tier ids a Codex model declares, e.g. ["priority"] for Fast; [] when it declares
    none or is unknown."""
    return list(_TIERS.get(_clean(model)) or [])


# What Codex says each model is, in its own words (the `description` from model/list), kept so the
# automatic background picker (auto_background.py) can read it without starting another app-server.
_DESCRIPTIONS: dict[str, str] = {}


def description_for(model: str) -> str:
    return str(_DESCRIPTIONS.get(_clean(model)) or '')


def _remember_descriptions(models) -> None:
    for entry in models or []:
        if entry.get('id'):
            words = str(entry.get('display_name') or '').split()
            words += ['-'] + str(entry.get('description') or '').split()
            _DESCRIPTIONS[entry['id']] = ' '.join(words).strip(' -')


def _remember_tiers(models) -> None:
    for entry in models or []:
        if entry.get('id'):
            _TIERS[entry['id']] = list(entry.get('service_tiers') or [])


def _remember_efforts(models) -> None:
    for entry in models or []:
        declared = [level for level in entry.get('supported_reasoning_efforts') or [] if level]
        if entry.get('id') and declared:
            _EFFORTS[entry['id']] = declared


# Codex's effort scale from lightest to heaviest. It only ORDERS the ladder a model declares; which
# levels a model takes is still Codex's word.
_SCALE = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max')


def muc_cho(model: str, level: str) -> str:
    """Naota's level to a Codex effort, taken from THAT MODEL'S OWN ladder. "" means pass none.

    There is deliberately no hand-written translation table: Codex changes its ladder per model and
    per release (`minimal` exists on only a few models, `xhigh` came later). A copied table goes
    wrong silently, and a value the model does not accept breaks the whole chat turn. Every value
    returned here comes from the list Codex just declared for that model, so it never sends a
    level the model does not understand.

    Rule: "ultra" is Naota's top step, so it always maps to the HIGHEST level the model has. The
    other steps keep their own name when the model has it, otherwise fall back to the nearest LOWER
    level: down, never up, because up spends more than the user chose."""
    accepted = efforts_for(model)
    ladder = [step for step in _SCALE if step in accepted]
    if not ladder or not level or level == 'off':
        return ''
    if level == 'ultra':
        return ladder[-1]
    if level in ladder:
        return level
    if level not in _SCALE:
        return ''
    rank = _SCALE.index(level)
    below = [step for step in ladder if _SCALE.index(step) < rank]
    return below[-1] if below else ladder[0]


def _tier_ids(declared) -> list:
    return [
        str(tier.get('id')) for tier in declared or [] if isinstance(tier, dict) and tier.get('id')
    ]


def _effort_ids(declared) -> list:
    return [
        str(option.get('reasoningEffort'))
        for option in declared or []
        if isinstance(option, dict) and option.get('reasoningEffort')
    ]


def _picker_entry(raw: dict, ident: str) -> dict:
    return dict(
        id=ident,
        display_name=str(raw.get('displayName') or ident),
        description=str(raw.get('description') or ''),
        is_default=bool(raw.get('isDefault')),
        default_reasoning_effort=raw.get('defaultReasoningEffort'),
        supported_reasoning_efforts=_effort_ids(raw.get('supportedReasoningEfforts')),
        upgrade=raw.get('upgrade'),
        # Fast mode: the tier ids the model declares ("priority" is Fast).
        service_tiers=_tier_ids(raw.get('serviceTiers')),
        default_service_tier=raw.get('defaultServiceTier'),
    )


def _normalize_items(items: Any) -> list[dict]:
    """Tidy a model/list answer: Codex's picker order is kept and hidden entries are dropped."""
    rows = items if isinstance(items, list) else []
    tidy: list[dict] = []
    taken: set[str] = set()
    for raw in rows:
        if isinstance(raw, dict) and not raw.get('hidden'):
            ident = str(raw.get('id') or raw.get('model') or '').strip()
            if ident and ident not in taken:
                taken.add(ident)
                tidy.append(_picker_entry(raw, ident))
    # Codex usually lists the default first already. Make sure of it, so Naota's fallback also picks
    # the current default should upstream change the order.
    tidy.sort(key=lambda entry: not entry['is_default'])
    return tidy


_HANDSHAKE = {
    'method': 'initialize',
    'id': 0,
    'params': {'clientInfo': {'name': 'naota', 'title': 'NAOTA', 'version': '1.0'}},
}
# How the app-server is started: line-buffered text pipes, stderr thrown away.
_PIPES = {
    'stdin': subprocess.PIPE,
    'stdout': subprocess.PIPE,
    'stderr': subprocess.DEVNULL,
    'text': True,
    'encoding': 'utf-8',
    'errors': 'replace',
    'bufsize': 1,
}
# Failures that mean "no live list", so the caller falls back.
_LAUNCH_ERRORS = (OSError, ValueError, subprocess.SubprocessError)
# What the inbox wait leaves when nothing came in time.
_NOTHING = object()


class _AppServer:
    """One short-lived `codex app-server`: JSON lines in, replies matched by request id."""

    def __init__(self, deadline: float):
        self.deadline = deadline
        self.process = None
        self.inbox: queue.Queue = queue.Queue()

    def start(self, command: list, popen_factory, codex_home) -> None:
        self.process = popen_factory(
            command, **_PIPES, creationflags=_no_window(), env=codex_env(codex_home)
        )
        threading.Thread(target=self._listen, name='naota-codex-models', daemon=True).start()

    def _listen(self) -> None:
        process = self.process
        assert process is not None and process.stdout is not None
        try:
            for raw in iter(process.stdout.readline, ''):
                with suppress(TypeError, json.JSONDecodeError):
                    self.inbox.put(json.loads(raw))
        finally:
            # None tells waiters the stream ended.
            self.inbox.put(None)

    def send(self, payload: dict) -> None:
        process = self.process
        assert process is not None and process.stdin is not None
        process.stdin.write(json.dumps(payload, ensure_ascii=False) + '\n')
        process.stdin.flush()

    def reply_to(self, request_id: int) -> dict | None:
        """The reply carrying this id; None when the stream ends or time runs out."""
        while time.monotonic() < self.deadline:
            message = _NOTHING
            with suppress(queue.Empty):
                message = self.inbox.get(timeout=max(0.05, self.deadline - time.monotonic()))
            if message is _NOTHING or message is None:
                break
            if isinstance(message, dict) and message.get('id') == request_id:
                return message
        return None

    def ask(self, request: dict) -> dict | None:
        self.send(request)
        return self.reply_to(request['id'])

    def all_models(self) -> list | None:
        """Every page of model/list; None when a page fails."""
        gathered: list = []
        next_page = None
        for request_id in itertools.count(1):
            if time.monotonic() >= self.deadline:
                break
            params: dict[str, Any] = {'limit': 100, 'includeHidden': False}
            if next_page:
                params['cursor'] = next_page
            page = self.ask({'method': 'model/list', 'id': request_id, 'params': params})
            if not page or page.get('error'):
                return None
            body = page.get('result') or {}
            gathered.extend(body.get('data') or [])
            next_page = body.get('nextCursor')
            if not next_page:
                break
        return gathered

    def shut(self) -> None:
        """Never leave the app-server running after the request."""
        process = self.process
        if process is None:
            return
        with suppress(Exception):
            if process.stdin:
                process.stdin.close()
        try:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=2)
        except Exception:  # noqa: BLE001 - terminate failed or it would not stop: force it
            with suppress(Exception):
                process.kill()


def _summary(models: list) -> dict:
    _remember_efforts(models)
    _remember_tiers(models)
    _remember_descriptions(models)
    fallback = models[0]['id']
    return dict(
        models=[entry['id'] for entry in models],
        items=models,
        default_model=next((entry['id'] for entry in models if entry['is_default']), fallback),
        source='codex-app-server',
    )


def list_models(
    timeout: float = 20.0,
    cli_path: str | None = None,
    popen_factory=subprocess.Popen,
    codex_home: str | None = None,
) -> dict | None:
    """Ask Codex app-server for ``model/list``.

    Returns ``None`` when the CLI is old, missing or signed out, so the caller can use its fallback
    source. The subprocess never outlives the request.

    ``codex_home``: the login folder of an extra ChatGPT account (plan_accounts), so the list is
    that account's own. None asks account 1's folder, as before."""
    binary = cli_path or find_codex_cli()
    if not binary:
        return None
    server = _AppServer(time.monotonic() + max(1.0, float(timeout)))
    answer = None
    try:
        server.start([binary, 'app-server'], popen_factory, codex_home)
        greeting = server.ask(_HANDSHAKE)
        if greeting and not greeting.get('error'):
            server.send({'method': 'initialized', 'params': {}})
            listed = server.all_models()
            models = [] if listed is None else _normalize_items(listed)
            if models:
                answer = _summary(models)
    except _LAUNCH_ERRORS:
        answer = None
    finally:
        server.shut()
    return answer
