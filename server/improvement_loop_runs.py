"""Self-learning runs on one user skill, started by the owner (the product side of server/improvement_loop.py).

Next to the skill the owner keeps examples with known answers: `skills/<slug>/examples.json`, a list of
`{"prompt": ..., "expected": ..., "family"?: ...}` that Naota can also write from chat. They are split
deterministically into tuning cases and sealed qualification cases (10 sealed at least, so a verdict is
possible). The loop then runs on the skill BODY alone with the brain's selected engine in text-only mode
(no tools, no MCP, no files), and the report is stored. The improver never receives the frontmatter
(name, description, group...).

Nothing changes before the owner presses Apply. Apply is offered only for a "helped" verdict on a sealed
set that was never used before, keeps a backup under the state folder, and writes the original
frontmatter plus the chosen body only while the skill file still holds the exact bytes the run began
with. System and pack skills are refused.

Each run is a file under `<state>/improvement/loops/<brain-key>/`, one at a time per brain, carrying the
server boot id and a heartbeat. A run still "running" after a restart or a hung engine is marked
interrupted, and the owner may cancel. No setup at all: no key, package or setting beyond the engine the
user already picked.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Callable

import improvement_loop as L
from improvement_store import ConflictError

MAX_EXAMPLES = 40
MAX_EXAMPLES_BYTES = 1_000_000
MIN_TUNING, MIN_QUALIFICATION = 3, 10
MAX_PROMPT_CHARS = 6000
# Fifteen minutes without progress: that run is not coming back.
STALE_AFTER_S = 900
_RUN = re.compile(r'ilr_[0-9a-f]{24}')
# Unique per server process.
BOOT_ID = secrets.token_hex(8)

_SUMMARY_KEYS = ('run_id', 'slug', 'state', 'created_at')
_FILE_RETRIES = 20
_FILE_RETRY_PAUSE = 0.05


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _norm(value):
    """Comparable form of an answer: trimmed strings, sorted keys, lists as sets, booleans tagged."""
    if isinstance(value, bool):
        # Tagged so that True never equals 1.
        return ('bool', value)
    if isinstance(value, dict):
        return {str(key): _norm(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        normalised = [_norm(item) for item in value]
        try:
            return sorted(normalised, key=_canonical)
        except TypeError:
            return normalised
    if isinstance(value, str):
        return value.strip()
    return value


def parse_json_output(text: str):
    text = text.strip()
    if '```' in text:
        # Take the first fenced block, without its "json" language tag.
        text = text.split('```')[1]
        if text.startswith('json'):
            text = text[4:]
    openings = [index for index in (text.find('{'), text.find('[')) if index >= 0]
    if not openings:
        raise ValueError('no_json')
    closing = max(text.rfind('}'), text.rfind(']'))
    return json.loads(text[min(openings) : closing + 1])


def _verdict(ok: bool, wrong_feedback: str, right_feedback: str = 'correct') -> dict:
    return {
        'pass': ok,
        'score': 1.0 if ok else 0.0,
        'feedback': right_feedback if ok else wrong_feedback,
    }


def _compare_fields(expected: dict, got: dict) -> dict:
    names = sorted(expected)
    misses = []
    for name in names:
        if _norm(got.get(name)) == _norm(expected[name]):
            continue
        want = json.dumps(expected[name], ensure_ascii=False)
        have = json.dumps(got.get(name), ensure_ascii=False)
        misses.append(f'{name}: expected {want}, got {have}')
    return {
        'pass': not misses,
        'score': (len(names) - len(misses)) / max(1, len(names)),
        'feedback': '; '.join(misses)[:1500] if misses else 'all fields correct',
    }


def check(case, output: str) -> dict:
    """Structured answers are compared field by field (lists as sets); plain text after trimming."""
    expected = case.answer
    structured = expected is None or isinstance(expected, (dict, list))
    if not structured:
        same = output.strip().casefold() == str(expected).strip().casefold()
        return _verdict(same, f'expected {expected}')
    try:
        if expected is None:
            got = json.loads(output.strip() or 'null')
        else:
            got = parse_json_output(output)
    except Exception:  # noqa: BLE001
        return {
            'pass': False,
            'score': 0.0,
            'feedback': "the answer must be JSON in the skill's format",
        }
    if isinstance(expected, dict) and isinstance(got, dict):
        return _compare_fields(expected, got)
    return _verdict(_norm(got) == _norm(expected), 'different answer')


def split_frontmatter(text: str) -> tuple:
    """(frontmatter block with its fences, body); only the body ever reaches the improver.

    A BOM and CRLF line ends are normalised first, so a file saved on Windows still splits (Apply
    writes LF).
    """
    text = text.lstrip('\ufeff').replace('\r\n', '\n')
    if not text.startswith('---\n'):
        return '', text
    fence = text.find('\n---\n', 4)
    if fence <= 0:
        return '', text
    cut = fence + 5
    return text[:cut], text[cut:]


def _read_examples(path: Path) -> list:
    """(family, prompt, expected) of every example, after the size, count and shape checks."""
    if not path.is_file():
        raise ValueError('examples_missing')
    if path.stat().st_size > MAX_EXAMPLES_BYTES:
        raise ValueError('examples_too_large')
    raw = json.loads(path.read_text(encoding='utf-8'))
    if type(raw) is not list:
        raise ValueError('examples_count')
    if not MIN_TUNING + MIN_QUALIFICATION <= len(raw) <= MAX_EXAMPLES:
        raise ValueError('examples_count')
    examples, seen = [], set()
    for position, item in enumerate(raw, start=1):
        if type(item) is not dict:
            raise ValueError('examples_shape')
        prompt = item.get('prompt')
        if type(prompt) is not str or 'expected' not in item:
            raise ValueError('examples_shape')
        if not 1 <= len(prompt) <= MAX_PROMPT_CHARS:
            raise ValueError('examples_shape')
        family = str(item.get('family') or f'example-{position}')
        if family in seen:
            raise ValueError('examples_family_repeated')
        seen.add(family)
        examples.append((family, prompt, item['expected']))
    return examples


def _numbered(prefix: str, split: str, examples) -> list:
    return [
        L.Case(f'{prefix}{number:02d}', family, split, prompt, expected)
        for number, (family, prompt, expected) in enumerate(examples, start=1)
    ]


def load_cases(root: Path, slug: str, consumed: frozenset = frozenset()) -> list:
    """`consumed`: sealed families that already judged a candidate of this skill.

    Their answers are no longer secret, so they move to the tuning side and the sealed side is drawn
    from fresh families only.
    """
    examples = _read_examples(Path(root) / 'skills' / slug / 'examples.json')
    # Deterministic split by family hash: roughly a quarter tuning (3 at least), the rest sealed
    # (10 at least).
    known = sorted((entry for entry in examples if entry[0] in consumed), key=lambda e: e[0])
    fresh = sorted(
        (entry for entry in examples if entry[0] not in consumed), key=lambda e: _sha256(e[0])
    )
    tuning_count = max(MIN_TUNING - len(known), len(examples) // 4 - len(known), 0)
    if len(fresh) - tuning_count < MIN_QUALIFICATION:
        raise ValueError('examples_need_fresh_sealed' if known else 'examples_count')
    tuning = known + fresh[:tuning_count]
    sealed = fresh[tuning_count:]
    return _numbered('t', 'tuning', tuning) + _numbered('q', 'qualification', sealed)


def _judged_a_candidate(run) -> bool:
    """A finished run whose sealed set judged something other than the base skill."""
    chosen = (run.get('result') or {}).get('chosen')
    return run.get('state') == 'done' and chosen not in (None, 'base')


def consumed_families(runs: list, slug: str) -> frozenset:
    """Sealed families of this skill's earlier runs that judged a real candidate."""
    used = set()
    for run in runs:
        if run.get('slug') == slug and _judged_a_candidate(run):
            used.update(run.get('sealed_families', []))
    return frozenset(used)


def sealed_hash(cases: list) -> str:
    sealed = sorted((case.family, case.prompt) for case in cases if case.split == 'qualification')
    return _sha256(json.dumps(sealed, ensure_ascii=False))


def estimate_calls(cases: list, k: int = 1) -> int:
    tuning = sum(case.split == 'tuning' for case in cases)
    sealed = len(cases) - tuning
    # Tuning rolls, then the improver calls, then two arms times two repeats on the sealed set.
    return tuning * (1 + 3 * k) + 3 * k + 4 * sealed


def _summary(run: dict) -> dict:
    return {name: run[name] for name in _SUMMARY_KEYS}


def _start_thread(fn):
    threading.Thread(target=fn, daemon=True, name='naota-improvement-loop').start()


class LoopRuns:
    def __init__(
        self,
        state_dir: Path,
        *,
        engines: Callable,
        protected: Callable[[str, str], bool],
        clock: Callable[[], float] = time.time,
        spawn: Callable = None,
    ):
        """`engines(brain)` gives (solve, improve) for the brain's selected engine in text-only mode and
        raises when that engine cannot run text-only. `protected(brain, slug)` is True for system and
        pack skills."""
        self.root = Path(state_dir)
        self.engines = engines
        self.protected = protected
        self.clock = clock
        self.spawn = spawn or _start_thread
        self._lock = threading.Lock()
        self._cancel: set = set()
        # Runs whose worker lives in this process; those are never marked interrupted.
        self._live: set = set()

    # Run files

    def _dir(self, brain: str) -> Path:
        folder = self.root / 'improvement' / 'loops' / _sha256(brain)[:24]
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _save(self, brain, run):
        final = self._dir(brain) / f'{run["run_id"]}.json'
        staging = final.with_name(f'{final.name}.{threading.get_ident()}.tmp')
        staging.write_bytes(json.dumps(run, ensure_ascii=False, indent=1).encode('utf-8'))
        # Windows refuses the replace while a poll has the file open, so retry for a moment.
        for _ in range(_FILE_RETRIES):
            try:
                staging.replace(final)
            except PermissionError:
                time.sleep(_FILE_RETRY_PAUSE)
            else:
                return
        staging.replace(final)

    def _read(self, path: Path):
        for _ in range(_FILE_RETRIES):
            try:
                return json.loads(path.read_text(encoding='utf-8'))
            except PermissionError:
                time.sleep(_FILE_RETRY_PAUSE)
            except (OSError, ValueError):
                # Half written or gone: skip it this round.
                return None
        return None

    def _is_abandoned(self, run) -> bool:
        if run.get('state') != 'running' or run['run_id'] in self._live:
            return False
        if run.get('boot_id') != BOOT_ID:
            return True
        return self.clock() - run.get('heartbeat_at', 0) > STALE_AFTER_S

    def _runs(self, brain: str) -> list:
        found = []
        for path in self._dir(brain).glob('ilr_*.json'):
            run = self._read(path)
            if run is None:
                continue
            if self._is_abandoned(run):
                # After a restart or a hung engine it never returns, and it must not block the next run.
                run.update(state='failed', error='interrupted', finished_at=self.clock())
                self._save(brain, run)
            found.append(run)
        found.sort(key=lambda run: run['created_at'], reverse=True)
        return found

    def get(self, brain: str, run_id: str) -> dict:
        if type(run_id) is not str or not _RUN.fullmatch(run_id):
            raise ValueError('invalid_loop_run')
        match = next((run for run in self._runs(brain) if run['run_id'] == run_id), None)
        if match is None:
            raise PermissionError('loop_run_unavailable')
        return match

    def status(self, brain: str, slug: str) -> dict:
        import skill_router as SR

        if type(slug) is not str or not SR.valid_file_slug(slug):
            raise ValueError('invalid_skill')
        history = [run for run in self._runs(brain) if run.get('slug') == slug]
        try:
            cases = load_cases(Path(brain), slug, consumed_families(history, slug))
        except (OSError, ValueError) as error:
            examples = {'ok': False, 'reason': str(error)}
        else:
            tuning = sum(case.split == 'tuning' for case in cases)
            examples = {
                'ok': True,
                'tuning': tuning,
                'qualification': sum(case.split == 'qualification' for case in cases),
                'estimated_calls': estimate_calls(cases),
            }
        return {
            'examples': examples,
            'protected': bool(self.protected(brain, slug)),
            'exists': SR.read_skill_asset(Path(brain), slug) is not None,
            'runs': history[:10],
        }

    # Starting and running

    def start(self, brain: str, slug: str, *, event_key: str, k: int = 1) -> dict:
        import skill_router as SR

        if type(slug) is not str or not SR.valid_file_slug(slug):
            raise ValueError('invalid_skill')
        if self.protected(brain, slug):
            raise PermissionError('skill_protected')
        skill = SR.read_skill_asset(Path(brain), slug)
        if skill is None:
            raise PermissionError('skill_unavailable')
        try:
            frontmatter, body = split_frontmatter(skill.content.decode('utf-8'))
        except UnicodeDecodeError:
            raise ValueError('skill_not_utf8') from None
        # Raises when the selected engine cannot run text-only.
        solve, improve = self.engines(brain)
        with self._lock:
            history = self._runs(brain)
            for earlier in history:
                if earlier.get('event_key') == event_key:
                    # The very same request sent again.
                    return _summary(earlier)
            if any(earlier.get('state') == 'running' for earlier in history):
                raise ConflictError('loop_run_busy')
            cases = load_cases(Path(brain), slug, consumed_families(history, slug))
            seal = sealed_hash(cases)
            reused = any(
                earlier.get('slug') == slug
                and earlier.get('sealed_hash') == seal
                and _judged_a_candidate(earlier)
                for earlier in history
            )
            now = self.clock()
            run = {
                'run_id': f'ilr_{secrets.token_hex(12)}',
                'slug': slug,
                'state': 'running',
                'k': int(k),
                'event_key': event_key,
                'base_hash': skill.content_hash,
                'sealed_hash': seal,
                'sealed_reused': reused,
                'sealed_families': sorted(
                    case.family for case in cases if case.split == 'qualification'
                ),
                'boot_id': BOOT_ID,
                'created_at': now,
                'heartbeat_at': self.clock(),
                'estimated_calls': estimate_calls(cases, k),
                'progress': [],
                'result': None,
                'error': '',
            }
            self._live.add(run['run_id'])
            self._save(brain, run)

        def work():
            self._work(brain, run, cases, solve, improve, frontmatter, body)

        self.spawn(work)
        return _summary(run)

    def _work(self, brain, run, cases, solve, improve, frontmatter, body):
        run_id = run['run_id']

        def on_event(kind, data):
            entry = {'kind': kind}
            entry.update((name, value) for name, value in data.items() if name != 'tuning')
            run['progress'].append(entry)
            run['heartbeat_at'] = self.clock()
            try:
                self._save(brain, run)
            except OSError:
                # Progress is only a convenience; the run carries on and saves its result at the end.
                pass

        try:
            loop = L.Loop(
                cases,
                solve=solve,
                improve=improve,
                check=check,
                width=3,
                on_event=on_event,
                stop=lambda: run_id in self._cancel,
            )
            outcome = loop.run(body, k=run['k'], qualification_repeats=2)
            report = dict(outcome.report)
            if run['sealed_reused'] and report.get('verdict') == 'helped':
                # These sealed cases already judged an earlier candidate, so a repeat proves nothing.
                report.update(verdict='inconclusive', reason='sealed_set_reused')
            finished = outcome.to_dict()
            finished['report'] = report
            finished['chosen_text'] = frontmatter + outcome.versions.get(outcome.chosen, body)
            run['result'] = finished
            run['state'] = 'done'
        except L.LoopStopped:
            run['state'] = 'cancelled'
            run['error'] = 'owner_cancel'
        except L.EngineUnavailable as error:
            run['state'] = 'failed'
            run['error'] = f'engine_unavailable: {error}'[:300]
        except Exception as error:  # noqa: BLE001 - a failed run is reported and nothing is applied
            run['state'] = 'failed'
            run['error'] = f'{type(error).__name__}: {error}'[:300]
        run['finished_at'] = self.clock()
        self._cancel.discard(run_id)
        self._live.discard(run_id)
        try:
            self._save(brain, run)
        except OSError:
            # The heartbeat then lapses and the next read marks the run interrupted.
            pass

    def cancel(self, brain: str, run_id: str) -> dict:
        run = self.get(brain, run_id)
        if run.get('state') != 'running':
            raise ConflictError('loop_run_not_running')
        self._cancel.add(run_id)
        run['cancel_requested'] = True
        self._save(brain, run)
        return {'run_id': run_id, 'cancelling': True}

    # Applying the chosen text

    def apply(self, brain: str, run_id: str) -> dict:
        """Write the chosen text into the owner's skill: helped verdicts only, over unchanged bytes only."""
        import skill_router as SR

        with self._lock:
            run = self.get(brain, run_id)
            result = run.get('result') or {}
            if run.get('applied_at') or not _judged_a_candidate(run):
                raise PermissionError('loop_run_nothing_to_apply')
            verdict = (result.get('report') or {}).get('verdict')
            if verdict != 'helped':
                # As the spec says: inconclusive, hurt or a regression leaves the skill as it is.
                raise PermissionError(f'loop_run_{verdict or "unknown"}')
            slug = run['slug']
            if self.protected(brain, slug):
                raise PermissionError('skill_protected')

            def unchanged(asset):
                return asset is not None and asset.content_hash == run['base_hash']

            skill = SR.read_skill_asset(Path(brain), slug)
            if not unchanged(skill):
                raise ConflictError('loop_run_skill_changed')
            backup_dir = self._dir(brain) / 'backups'
            backup_dir.mkdir(exist_ok=True)
            backup = backup_dir / f'{slug}-{run_id}.md'
            backup.write_bytes(skill.content)
            destination = Path(brain) / skill.relative_path
            staging = destination.with_name(f'{destination.name}.{run_id}.tmp')
            # Always LF, never CRLF, even on Windows.
            staging.write_bytes(f'{result["chosen_text"].rstrip()}\n'.encode('utf-8'))
            if not unchanged(SR.read_skill_asset(Path(brain), slug)):
                staging.unlink(missing_ok=True)
                raise ConflictError('loop_run_skill_changed')
            staging.replace(destination)
            run['applied_at'] = self.clock()
            run['backup'] = str(backup)
            self._save(brain, run)
            return {'run_id': run_id, 'applied': True, 'backup': backup.name}
