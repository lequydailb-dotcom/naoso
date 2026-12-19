"""Pick each vendor's best speech-to-text model by reading the vendor's own model list.

Why: the owner wants Naota to move to a vendor's better Whisper by itself when the vendor ships
one, so nobody has to edit Naota and chase vendors. The model ids used to be constants
(`whisper-large-v3`, `gpt-4o-transcribe`, `gemini-2.5-flash`), which meant a new vendor model
reached no user until the code changed. The chat model pickers already read live lists
(main._fetch_provider_models); this module does the same for the ears.

Choice per vendor, from its list (read again once a day, in the background):
  - groq   active Whisper/transcribe models that are not English only; full size beats turbo
           or distil, then the newest version wins.
  - openai `*-transcribe` beats `whisper-*`, full beats mini, newest generation wins, and the
           undated alias (the vendor points it at its newest snapshot) beats a dated id.
           Diarize and realtime models reply in another shape, so they are skipped.
  - gemini stable `gemini-*-flash` (fast and takes audio), newest version; previews, lite,
           live, tts and image models are skipped.
The ChatGPT plan's ear needs none of this: its endpoint picks the model on the server side.

Safety rails, since the newest model does not always work:
  - a model Naota has not judged yet is SCORED FIRST (stt_gate): it hears the same short
    sentences as the model in use (Vietnamese, English, Vietnamese with English terms) and is
    taken only when it is not worse. Verdicts live in <STATE_DIR>/stt_models.json, so a restart
    scores nothing again, and a model that lost waits a month before another try. When nothing
    can be measured (no Edge voice reachable) the model in use stays, unless the vendor has
    stopped listing it;
  - a sentence never waits for the list: the first call uses the default and the list is read
    in the background;
  - a discovered model the vendor refuses is retried once with the default; if the default
    then hears, the new model is set aside for a day (`mark_bad`) and the log says so;
  - a model the owner pinned (`voice.stt_model` for Groq) beats any discovery;
  - `NAOTA_NO_STT_MODEL_DISCOVERY=1` switches discovery off (the test runner sets it, so no
    test reaches a vendor).
Ranking trusts the vendors' naming (version numbers, mini/turbo/preview words), which they have
kept stable for years; whether the newest model hears mixed Vietnamese and English at least as
well is measured by stt_gate rather than guessed.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

# The model each vendor starts from, and falls back to when a discovered one fails.
DEFAULTS = {'groq': 'whisper-large-v3', 'openai': 'gpt-4o-transcribe', 'gemini': 'gemini-2.5-flash'}
VENDORS = tuple(DEFAULTS)  # the vendors whose ear models are discovered

_DAY = 24 * 3600
LIST_TTL = _DAY  # how long a vendor's model list is trusted
LIST_RETRY = 3600  # the list could not be read: keep the old pick, ask again in an hour
BAD_TTL = _DAY  # a discovered model the vendor refused stays aside this long
REJECT_TTL = 30 * _DAY  # a model that scored worse is not scored again this long
GATE_RETRY = 3600  # nothing could be measured: score again in an hour
LIST_TIMEOUT = 15.0  # seconds for one model-list request
OFF_ENV = 'NAOTA_NO_STT_MODEL_DISCOVERY'

# (vendor, key fingerprint) -> {'model': id, 'next': epoch of the next list read}
_CACHE: dict = {}
# (vendor, model) -> epoch until which that model is not used
_BAD: dict = {}
# vendor -> {'accepted': id, 'rejected': {id: until}, 'last': scoring}; mirrored on disk
_VERDICTS: dict = {}
_LOADED = [False]  # becomes True once the verdict file has been read
# Background refreshes in flight; holding them here keeps the loop from dropping the tasks.
_TASKS: set = set()
_REFRESHING: set = set()  # (vendor, key fingerprint) slots being refreshed right now


def _fp(key: str | None) -> str:
    """Short, non-reversible tag of an API key, so each key keeps its own pick."""
    digest = hashlib.sha256(str(key or '').encode('utf-8')).hexdigest()
    return digest[:12]


def _slot(vendor: str, key: str) -> tuple:
    return vendor, _fp(key)


# ---- Ranking: a vendor's model list in, one model id (or '') out. No I/O. ----

# Date stamps such as -2025-03-20, -20250320 or -0125, and revisions like gemini-2.0-flash-001.
_DATE_STAMP = re.compile(r'-(?:20\d{2}-\d{2}-\d{2}|20\d{6}|\d{4})(?=$|-)')
_REVISION_TAIL = re.compile(r'-\d{3}$')
_DIGITS = re.compile(r'\d+')


def _version(model_id: str) -> tuple:
    """Up to three version numbers, dates and revisions ignored.

    "gpt-4o-transcribe" -> (4,), "gemini-2.5-flash" -> (2, 5), "whisper-large-v3-turbo" -> (3,).
    """
    plain = _DATE_STAMP.sub('', str(model_id or '').lower())
    plain = _REVISION_TAIL.sub('', plain)
    numbers = _DIGITS.findall(plain)[:3]
    return tuple(map(int, numbers))


def _dated(model_id: str) -> bool:
    lowered = str(model_id or '').lower()
    return _DATE_STAMP.search(lowered) is not None or _REVISION_TAIL.search(lowered) is not None


def _has(lowered: str, words) -> bool:
    """True when one of `words` appears in the id as its own dash, dot or underscore part."""
    for word in words:
        pattern = rf'(^|[-_.]){re.escape(word)}($|[-_.\d])'
        if re.search(pattern, lowered):
            return True
    return False


def _rank(models: list | None, id_of, scorer) -> str:
    """The best id among the models `scorer` accepts; `scorer` returns None to skip one.

    Scores are tuples compared left to right; equal scores fall back to the larger id.
    """
    scored = []
    for raw in models or []:
        entry = raw or {}
        model_id = id_of(entry)
        score = scorer(entry, model_id, model_id.lower())
        if score is not None:
            scored.append((score, model_id))
    return max(scored, default=(None, ''))[1]


def _created(entry: dict) -> int:
    return int(entry.get('created') or 0)


def _plain_id(entry: dict) -> str:
    return str(entry.get('id') or '')


def _gemini_id(entry: dict) -> str:
    full_name = str(entry.get('name') or entry.get('id') or '')
    return full_name.split('/')[-1]


_GROQ_ENGLISH_ONLY = ('en', 'distil', 'translate')
_GROQ_LIGHT = ('turbo', 'mini', 'lite', 'small', 'base', 'tiny')


def _groq_score(entry: dict, model_id: str, lowered: str):
    if 'whisper' not in lowered and 'transcribe' not in lowered:
        return None
    if entry.get('active') is False:
        return None
    # English only: a Vietnamese sentence would come back translated or lost.
    if lowered.endswith('-en') or _has(lowered, _GROQ_ENGLISH_ONLY):
        return None
    return (not _has(lowered, _GROQ_LIGHT), _version(model_id), _created(entry))


def rank_groq(models: list | None) -> str:
    return _rank(models, _plain_id, _groq_score)


_OPENAI_OTHER_SHAPES = ('diarize', 'realtime', 'tts', 'translate', 'preview')
_OPENAI_LIGHT = ('mini', 'nano', 'lite', 'turbo')


def _openai_score(entry: dict, model_id: str, lowered: str):
    transcribe = 'transcribe' in lowered
    # Skips a different reply shape, or anything that is not a plain transcription model.
    usable = transcribe or lowered.startswith('whisper')
    if not usable or _has(lowered, _OPENAI_OTHER_SHAPES):
        return None
    return (
        transcribe,
        not _has(lowered, _OPENAI_LIGHT),
        _version(model_id),
        not _dated(model_id),
        _created(entry),
    )


def rank_openai(models: list | None) -> str:
    return _rank(models, _plain_id, _openai_score)


# Not stable, not the full flash, or not a plain text answer.
_GEMINI_SKIP = (
    'preview',
    'exp',
    'experimental',
    'lite',
    'live',
    'tts',
    'image',
    'audio',
    'thinking',
    'latest',
    '8b',
    'native',
)


def _gemini_score(entry: dict, model_id: str, lowered: str):
    methods = entry.get('supportedGenerationMethods')
    writes_text = methods is None or 'generateContent' in methods
    full_flash = lowered.startswith('gemini-') and _has(lowered, ('flash',))
    if not (writes_text and full_flash) or _has(lowered, _GEMINI_SKIP):
        return None
    return (_version(model_id), not _dated(model_id), -len(model_id))


def rank_gemini(models: list | None) -> str:
    return _rank(models, _gemini_id, _gemini_score)


RANKERS = dict(groq=rank_groq, openai=rank_openai, gemini=rank_gemini)


# ---- Asking the vendor ----


_LIST_URLS = {
    'groq': 'https://api.groq.com/openai/v1/models',
    'openai': 'https://api.openai.com/v1/models',
    'gemini': 'https://generativelanguage.googleapis.com/v1beta/models',
}


def _list_request(vendor: str, key: str) -> tuple:
    """(url, extra keyword arguments for the GET) of the vendor's model list."""
    if vendor in ('groq', 'openai'):
        return _LIST_URLS[vendor], {'headers': {'Authorization': f'Bearer {key}'}}
    # Google reads the key from its own header and pages the list.
    google = {'headers': {'x-goog-api-key': key}, 'params': {'pageSize': 1000}}
    return _LIST_URLS['gemini'], google


async def _list_models(vendor: str, key: str) -> list[dict]:
    import httpx

    url, options = _list_request(vendor, key)
    async with httpx.AsyncClient(timeout=httpx.Timeout(LIST_TIMEOUT)) as client:
        response = await client.get(url, **options)
        if response.status_code != 200:
            raise RuntimeError(f'{vendor} models HTTP {response.status_code}')
        listing = response.json()
    rows = listing.get('models' if vendor == 'gemini' else 'data') or []
    return [row for row in rows if isinstance(row, dict)]


# ---- Verdicts kept on disk ----


def _verdict_path() -> Path:
    import config

    return Path(config.STATE_DIR) / 'stt_models.json'


def _stored_verdicts() -> dict:
    """What the verdict file holds; {} when it is missing, unreadable or not a table."""
    try:
        stored = json.loads(_verdict_path().read_text(encoding='utf-8'))
    except (ValueError, OSError):
        return {}
    return stored if isinstance(stored, dict) else {}


def _verdicts() -> dict[str, dict]:
    """The verdict table, read from disk the first time it is needed."""
    if not _LOADED[0]:
        _LOADED[0] = True
        for vendor, verdict in _stored_verdicts().items():
            if vendor in DEFAULTS and isinstance(verdict, dict):
                _VERDICTS[vendor] = verdict
    return _VERDICTS


def _write_verdicts() -> None:
    try:
        target = _verdict_path()
        staging = target.with_suffix('.tmp')
        text = json.dumps(_VERDICTS, ensure_ascii=False, indent=1)
        staging.write_text(text, encoding='utf-8')
        os.replace(staging, target)
    except OSError as error:
        print(f'[stt models] save: {error}', file=sys.stderr)


def accepted(vendor: str) -> str:
    """The model that won its scoring for `vendor` (or needed none); "" before any."""
    verdict = _verdicts().get(vendor) or {}
    return str(verdict.get('accepted') or '')


def _still_rejected(vendor: str, model: str) -> bool:
    verdict = _verdicts().get(vendor) or {}
    until = (verdict.get('rejected') or {}).get(model)
    return float(until) > time.time() if until else False


def _listed_ids(models: list) -> set:
    return {_gemini_id(entry) for entry in models}


def _log_failure(tag: str, vendor: str, error: Exception) -> None:
    print(f'[{tag}] {vendor}: {type(error).__name__}: {str(error)[:160]}', file=sys.stderr)


async def _judge(vendor, key, in_use, candidate, models, verdict, next_read):
    """Score `candidate` against `in_use`, record the verdict, and return (model, next read)."""
    import stt_gate

    try:
        outcome = await stt_gate.compare(vendor, key, in_use, candidate)
    except Exception as error:  # noqa: BLE001 - a scoring that breaks decides nothing
        _log_failure('stt gate', vendor, error)
        outcome = {'ok': None, 'reason': 'error'}
    record = {
        'at': int(time.time()),
        'in_use': in_use,
        'candidate': candidate,
        'reason': outcome.get('reason'),
        'scores': {
            in_use: outcome.get('current') or {},
            candidate: outcome.get('candidate') or {},
        },
    }
    passed = outcome.get('ok')
    chosen = in_use
    if passed is True:
        chosen = candidate
        verdict.update(accepted=candidate, last={**record, 'result': 'switch'})
    elif passed is False:
        verdict.setdefault('rejected', {})[candidate] = int(time.time() + REJECT_TTL)
        verdict['last'] = {**record, 'result': 'keep'}
    elif in_use not in _listed_ids(models):
        # Nothing was measured, but the vendor no longer offers the model in use.
        chosen = candidate
        verdict.update(accepted=candidate, last={**record, 'result': 'switch_unmeasured'})
    else:
        next_read = time.time() + GATE_RETRY
        verdict['last'] = {**record, 'result': 'unmeasured'}
    _write_verdicts()
    return chosen, next_read


async def refresh(vendor: str, key: str) -> str:
    """Read `vendor`'s model list now and return the model in use afterwards.

    A newer ear model is scored against the current one (stt_gate) and taken only when it is not
    worse.
    """
    slot = _slot(vendor, key)
    previous = (_CACHE.get(slot) or {}).get('model')
    current_model = previous or accepted(vendor) or DEFAULTS[vendor]
    try:
        listing = await _list_models(vendor, key)
    except Exception as error:  # noqa: BLE001 - no list means the model we had, never a lost sentence
        _log_failure('stt models', vendor, error)
        _CACHE[slot] = {'model': current_model, 'next': time.time() + LIST_RETRY}
        return current_model
    candidate = RANKERS[vendor](listing)
    next_read = time.time() + LIST_TTL
    verdict = _verdicts().setdefault(vendor, {})
    worth_scoring = (
        bool(candidate) and candidate != current_model and not _still_rejected(vendor, candidate)
    )
    chosen = current_model
    if worth_scoring:
        chosen, next_read = await _judge(
            vendor, key, current_model, candidate, listing, verdict, next_read
        )
    _CACHE[slot] = {'model': chosen, 'next': next_read}
    if chosen != current_model:
        print(f'[stt models] {vendor}: {current_model} -> {chosen}', file=sys.stderr)
    return chosen


def _refresh_in_background(vendor: str, key: str) -> None:
    slot = _slot(vendor, key)
    if slot in _REFRESHING:
        return
    try:
        event_loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop to run on: the next call from async code will try

    async def worker():
        try:
            await refresh(vendor, key)
        finally:
            _REFRESHING.discard(slot)

    _REFRESHING.add(slot)
    job = event_loop.create_task(worker())
    _TASKS.add(job)
    job.add_done_callback(_TASKS.discard)


def is_bad(vendor: str, model: str) -> bool:
    set_aside_until = _BAD.get((vendor, model))
    return set_aside_until > time.time() if set_aside_until else False


def _usable(vendor: str, model: str) -> str:
    """`model`, or the vendor's default while that model is set aside."""
    return DEFAULTS.get(vendor, '') if is_bad(vendor, model) else model


def best(vendor: str, key: str, pinned: str = '') -> str:
    """The model `vendor`'s ear should use right now; never waits on the network.

    A stale or missing pick is refreshed in the background while the default (or the last pick)
    serves the sentence.
    """
    return pinned or _discovered(vendor, key)


def _discovered(vendor: str, key: str) -> str:
    fallback = DEFAULTS.get(vendor, '')
    if vendor not in RANKERS or not key:
        return fallback
    known = _CACHE.get(_slot(vendor, key))
    stale = not known or time.time() >= known.get('next', 0)
    if stale and os.environ.get(OFF_ENV) != '1':
        _refresh_in_background(vendor, key)
    pick = (known or {}).get('model') or accepted(vendor) or fallback
    return _usable(vendor, pick)


def mark_bad(vendor: str, model: str) -> None:
    """A discovered model the vendor refused while its default worked: leave it aside a day."""
    fallback = DEFAULTS.get(vendor)
    if not model or model == fallback:
        return
    _BAD[vendor, model] = BAD_TTL + time.time()
    print(f'[stt models] {vendor}: {model} refused, back to {fallback} for a day', file=sys.stderr)


async def hear_with(vendor: str, key: str, pinned: str, run):
    """Transcribe with the best model; `run(model)` returns a dict like stt.groq_nghe.

    A discovered model that errors is tried once more with the default, and set aside when the
    default hears. A pinned model, or the default itself, is never retried.
    """
    chosen = best(vendor, key, pinned)
    first = await run(chosen)
    fallback = DEFAULTS.get(vendor, '')
    worth_retry = (
        not pinned
        and not first.get('ok')
        and first.get('ly_do') == 'loi'
        and bool(fallback)
        and chosen != fallback
    )
    if not worth_retry:
        return first
    second = await run(fallback)
    heard = second.get('ok') or second.get('ly_do') == 'khong_nghe_ro'
    if heard:
        mark_bad(vendor, chosen)
        return second
    return first


def current() -> dict[str, str]:
    """{vendor: model in use} for every key seen so far (settings page and logs)."""
    in_use = {}
    for (vendor, _fingerprint), pick in _CACHE.items():
        model_id = pick.get('model') or accepted(vendor) or DEFAULTS.get(vendor, '')
        in_use[vendor] = _usable(vendor, model_id)
    return in_use
