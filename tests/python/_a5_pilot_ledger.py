"""Building blocks of the A5 pilot runner.

Shared by `_a5_pilot_server.py`, `test_resonance_a5_pilot.py` and `test_resonance_a5_pilot_gate.py`:
the per-role call ledger, the mapping of a call's frames onto the host's own error rules, the
acceptance verdict, evidence preservation and the source check that runs before anything else.

The ledger is a single JSON document {"run_id", "caps": {"maker", "reviewer", "total"},
"calls": [...], "events": [...]} that is rewritten through fsync plus os.replace. Each engine use
by a background job (one engine build for one make or review turn) books its row BEFORE the engine
exists. The row's outcome follows the rules of `GoalDeps._ask`: an `error` frame; a `final` that
carries `is_error` or `dua_token`; a tool call during a text-only turn; empty or oversized text; a
sign-in failure notice; an exception; a cancel; a stream with no end frame; and `_ask`'s own final
verdict. An `ok` is provisional: a later error replaces it, while nothing turns an error back into
`ok`. Any outcome but `ok`, or a booked row that never got an outcome, CLOSES the ledger (the row
still counts). A ledger that is unreadable or malformed grants nothing and is left untouched. A
refused booking goes into `events` as `refused`; it is not a call.
"""

import asyncio
import contextlib
import contextvars
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

ROLES = ('maker', 'reviewer')
_STATUS_RE = re.compile(r'^[a-z][a-z_]{0,39}$')

CURRENT_CALL = contextvars.ContextVar('a5_pilot_call', default=0)

_CAP_KEYS = ('maker', 'reviewer', 'total')


def _failure_text(error: BaseException) -> str:
    return f'{type(error).__name__}: {str(error)[:200]}'


def _valid_status(status) -> bool:
    return bool(_STATUS_RE.match(str(status)))


def _caps_ok(caps) -> bool:
    return isinstance(caps, dict) and all(
        type(caps.get(key)) is int and caps[key] >= 0 for key in _CAP_KEYS
    )


def _call_ok(position: int, row) -> bool:
    return (
        isinstance(row, dict)
        and row.get('n') == position
        and row.get('role') in ROLES
        and isinstance(row.get('status'), str)
        and _valid_status(row['status'])
    )


class RoleLedger:
    """On-disk record of every model call per role, so the pilot can show afterwards exactly how
    many calls each role made and how each of them ended."""

    def __init__(self, path, phase_caps: dict):
        self.path = Path(path)
        self.phase_caps = dict(phase_caps or {})

    def write(self, ledger_doc: dict) -> None:
        staging = self.path.with_suffix(self.path.suffix + '.tmp')
        with open(staging, 'w', encoding='utf-8', newline='\n') as out:
            out.write(json.dumps(ledger_doc, ensure_ascii=False, indent=1))
            out.flush()
            os.fsync(out.fileno())
        os.replace(staging, self.path)

    def load(self) -> tuple:
        """(document, '') when the ledger is sound, otherwise (None, reason)."""
        try:
            doc = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            return None, f'ledger_unreadable: {type(error).__name__}'
        if not isinstance(doc, dict):
            return None, 'ledger_bad_shape'
        rows = doc.get('calls')
        if not isinstance(rows, list) or not _caps_ok(doc.get('caps')):
            return None, 'ledger_bad_shape'
        if not isinstance(doc.get('events'), list):
            return None, 'ledger_bad_shape'
        for position, row in enumerate(rows, 1):
            if not _call_ok(position, row):
                return None, f'ledger_bad_call_{position}'
        return doc, ''

    def event(self, ledger_doc: dict, kind: str, **kw) -> None:
        entry = {'kind': kind, 'at': time.time(), 'pid': os.getpid()}
        entry.update(kw)
        ledger_doc['events'].append(entry)

    def _refusal(self, doc: dict, role: str) -> str:
        """Why `role` may not book another call right now; '' means it may."""
        rows = doc['calls']
        if role not in ROLES:
            return 'role_other'
        if any(row['status'] == 'reserved' for row in rows):
            return 'reserved_without_outcome'
        first_bad = next((row['status'] for row in rows if row['status'] != 'ok'), None)
        if first_bad is not None:
            return 'halted_after_' + first_bad
        used = sum(1 for row in rows if row['role'] == role)
        limits = (int(self.phase_caps.get(role, 0)), int(doc['caps'].get(role, 0)))
        if any(used >= limit for limit in limits):
            return f'cap_{role}'
        if len(rows) >= int(doc['caps']['total']):
            return 'cap_total'
        return ''

    def reserve(self, role: str) -> tuple:
        """Book a row on disk before any engine is built. A refused role gets (0, reason) and
        must not go anywhere near the real model."""
        doc, problem = self.load()
        if problem:
            return 0, problem
        refusal = self._refusal(doc, role)
        if refusal:
            self.event(doc, 'refused', role=role, why=refusal, phase_caps=self.phase_caps)
            self.write(doc)
            return 0, refusal
        number = len(doc['calls']) + 1
        row = {'n': number, 'role': role, 'status': 'reserved'}
        row.update(at=time.time(), pid=os.getpid())
        doc['calls'].append(row)
        self.write(doc)
        return number, ''

    def _update_rows(self, call_no: int, accepts, status: str, kw: dict) -> None:
        doc, problem = self.load()
        if problem:
            return
        touched = False
        for row in doc['calls']:
            if row['n'] != call_no or not accepts(row['status']):
                continue
            if row['status'] == 'ok':
                kw = {**kw, 'downgraded_from': 'ok'}
            row.update(status=status, settled_at=time.time(), **kw)
            touched = True
        if touched:
            self.write(doc)

    def settle(self, call_no: int, status: str, **kw) -> None:
        """Give a booked row its outcome. Settling twice is a no-op, so a late cleanup can never
        overwrite the first outcome."""
        if status == 'reserved' or not _valid_status(status):
            return
        self._update_rows(call_no, lambda current: current == 'reserved', status, kw)

    def mark_bad(self, call_no: int, status: str, **kw) -> None:
        """Record a failure. It replaces a booked or provisional `ok` row; a row that already
        failed keeps its first error and is never turned back into ok."""
        if status in ('ok', 'reserved') or not _valid_status(status):
            return
        self._update_rows(call_no, lambda current: current in ('reserved', 'ok'), status, kw)

    def note(self, call_no: int, **kw) -> None:
        doc, problem = self.load()
        if problem:
            return
        for row in doc['calls']:
            if row['n'] == call_no:
                row.update(**kw)
        self.write(doc)

    def tripwire(self, role: str) -> None:
        doc, problem = self.load()
        if problem:
            return
        self.event(doc, 'tripwire', role=role)
        self.write(doc)


def host_text_verdict(text: str) -> str:
    """Judge a final text the way the host does: empty, oversized or a sign-in failure notice is
    an error, so the pilot and production agree on what failed."""
    body = str(text or '')
    if not body.strip():
        return 'empty_output'
    with contextlib.suppress(Exception):
        import resonance

        if len(body) > int(resonance.OUTPUT_MAX_CHARS):
            return 'output_too_large'
    with contextlib.suppress(Exception):
        import aux_engine

        if aux_engine.final_loi_dang_nhap(body):
            return 'engine_auth'
    return 'ok'


def _token_counts(frame: dict) -> dict:
    return {
        key: frame.get(key) for key in ('tokens_in', 'tokens_out') if frame.get(key) is not None
    }


class Counted:
    """Engine wrapper for one booked call that applies the host's failure rules to each frame.

    Every outcome uses up budget, and any outcome other than ok closes the ledger.
    """

    def __init__(self, inner, ledger: RoleLedger, call_no: int, text_verdict=host_text_verdict):
        # Our own attributes bypass __setattr__, which forwards everything else to the engine.
        for name, value in (
            ('inner', inner),
            ('ledger', ledger),
            ('n', call_no),
            ('text_verdict', text_verdict),
        ):
            object.__setattr__(self, name, value)

    def __getattr__(self, k):
        return getattr(self.inner, k)

    def __setattr__(self, k, new_value):
        setattr(self.inner, k, new_value)

    def _judge_final(self, frame: dict, tool_calls: int):
        """Failure status for a `final` frame, or None when it settles the call as ok."""
        if frame.get('dua_token'):
            return ('engine_session_race', {})
        if frame.get('is_error'):
            return ('engine_result_error', {'subtype': str(frame.get('subtype') or '')[:60]})
        if tool_calls:
            return ('tool_call_in_text_only', {})
        verdict = self.text_verdict(frame.get('content') or '')
        return None if verdict == 'ok' else (verdict, {})

    async def query(self, prompt):
        tool_calls = 0
        concluded = False  # an outcome (good or bad) is already on the ledger
        suspended = False  # we are paused at our own `yield`, handing a frame to the caller

        def fail(status, **details):
            nonlocal concluded
            self.ledger.mark_bad(self.n, status, **details)
            concluded = True

        try:
            async for frame in self.inner.query(prompt):
                kind = frame.get('type') if isinstance(frame, dict) else None
                if kind == 'tool_call':
                    tool_calls += 1
                    fail('tool_call_in_text_only')
                elif kind == 'error':
                    fail('engine_error', error=str(frame.get('content') or '')[:300])
                elif kind == 'final':
                    problem = self._judge_final(frame, tool_calls)
                    if problem is None:
                        self.ledger.settle(self.n, 'ok', **_token_counts(frame))
                        concluded = True
                    else:
                        fail(problem[0], **problem[1])
                suspended = True
                yield frame
                suspended = False
        except (asyncio.CancelledError, GeneratorExit) as stop:
            # Closed while the caller held a frame after an outcome was known: nothing to add.
            if not (suspended and concluded):
                cancelled = isinstance(stop, asyncio.CancelledError) and not suspended
                fail('cancelled' if cancelled else 'no_final')
            raise
        except Exception as error:  # noqa: BLE001
            fail('exception', error=_failure_text(error))
            raise
        if not concluded:
            fail('no_final')


def wrap_factory(real_factory, ledger: RoleLedger, role_of, text_verdict=host_text_verdict):
    """Engine factory that books the ledger first and builds second, so a refused role never
    reaches `real_factory`."""

    def factory(system_prompt, tag='resonance'):
        call_no, refusal = ledger.reserve(role_of(system_prompt))
        if not call_no:
            return None, {'blocked': f'pilot_ledger:{refusal}'}
        CURRENT_CALL.set(call_no)
        try:
            engine, info = real_factory(system_prompt, tag)
        except Exception as error:  # noqa: BLE001
            ledger.mark_bad(call_no, 'not_built', error=_failure_text(error))
            raise
        details = info or {}
        if engine is None:
            trimmed = {key: str(value)[:200] for key, value in details.items()}
            ledger.mark_bad(call_no, 'not_built', info=trimmed)
            return None, info
        identity = {key: details.get(key) for key in ('provider', 'model') if details.get(key)}
        ledger.note(call_no, engine=identity)
        return Counted(engine, ledger, call_no, text_verdict), info

    return factory


def _host_status(code: str) -> str:
    return 'host_' + re.sub(r'[^a-z_]', '_', code.lower())[:34]


def wrap_ask(orig_ask, ledger: RoleLedger):
    """Second layer on `GoalDeps._ask`: the host may still call a turn failed after the engine
    looked fine, and then the row of the call that was just built must go down too."""

    def lower(status, **details):
        call_no = CURRENT_CALL.get()
        if call_no:
            ledger.mark_bad(call_no, status, **details)

    async def ask(self, system_prompt, prompt):
        scope = CURRENT_CALL.set(0)
        try:
            try:
                reply = await orig_ask(self, system_prompt, prompt)
            except asyncio.CancelledError:
                lower('cancelled')
                raise
            except Exception as error:  # noqa: BLE001
                lower('exception', error=_failure_text(error))
                raise
            code = str(getattr(reply, 'error_code', '') or '')
            if code and getattr(reply, 'called', False):
                lower(_host_status(code), host_error=code)
            return reply
        finally:
            CURRENT_CALL.reset(scope)

    return ask


def ledger_counts(ledger_doc: dict) -> dict:
    rows = ledger_doc['calls']
    events = ledger_doc['events']
    failed = [row for row in rows if row['status'] != 'ok']
    return {
        'maker': sum(row['role'] == 'maker' for row in rows),
        'reviewer': sum(row['role'] == 'reviewer' for row in rows),
        'total': len(rows),
        'not_ok': [row['status'] for row in failed],
        'not_ok_roles': [row['role'] for row in failed],
        'refused': [item.get('why') for item in events if item.get('kind') == 'refused'],
        'tripwire': sum(item.get('kind') == 'tripwire' for item in events),
    }


def classify(
    status: str,
    verdicts: list,
    work: list,
    refused: list,
    block_reason: str = '',
    reviewer_failed: bool = False,
) -> str:
    """Name the branch that really happened, from what the store and the ledger show (the runner
    does not force it). Equivalent signals, like the host refunding a call or the engine being
    blocked, land on the same branch."""
    first_work = work[0] if work else None
    if first_work is not None and first_work != 'succeeded':
        return 'maker_error'
    if reviewer_failed:
        return 'reviewer_error'
    if status == 'succeeded':
        if verdicts == ['pass']:
            return 'pass_first'
        if verdicts == ['needs_changes', 'pass']:
            return 'one_fix_then_pass'
    if verdicts[:2] == ['needs_changes', 'needs_changes'] and _stopped_by_cap(
        refused, block_reason
    ):
        return 'pilot_cap_after_two_reviews'
    if verdicts:
        return 'review_unknown' if verdicts[-1] == 'unknown' else 'other'
    return 'maker_not_met' if first_work == 'succeeded' else 'no_review'


def _stopped_by_cap(refused: list, block_reason: str) -> bool:
    if any(str(reason).startswith('cap_') for reason in refused):
        return True
    return block_reason in ('budget', 'engine_blocked')


_OPEN = {'goal': 'active', 'result': 'business_incomplete'}
_DONE = {'goal': 'succeeded', 'result': 'pending_content_review'}
BRANCH_RULES = {
    'pass_first': {'calls': (1, 1), **_DONE},
    'one_fix_then_pass': {'calls': (2, 2), **_DONE},
    'pilot_cap_after_two_reviews': {'calls': (2, 2), **_OPEN},
    'review_unknown': {'calls': (1, 1), **_OPEN},
    'maker_not_met': {'calls': (1, 0), **_OPEN},
}
EXIT_CODES = {'pending_content_review': 0, 'business_incomplete': 2}


def _saved_ok(saved: list, role: str) -> int:
    return sum(1 for item in saved if item.get('role') == role and item.get('ok') is True)


def _branch_problems(run_report: dict, rule: dict, final_counts: dict) -> list:
    """Ways the end evidence disagrees with what the claimed branch requires."""
    problems = []
    makers, reviewers = rule['calls']
    ledger_pair = (final_counts.get('maker'), final_counts.get('reviewer'))
    if ledger_pair != (makers, reviewers):
        problems.append(
            f'sổ ({ledger_pair[0]}, {ledger_pair[1]}) khác số của nhánh ({makers}, {reviewers})'
        )
    store = run_report.get('store_B') or {}
    team = store.get('team_calls') or {}
    store_pair = ((team.get('maker') or {}).get('used'), (team.get('reviewer') or {}).get('used'))
    if store_pair != (makers, reviewers):
        problems.append('sổ vai của kho khác số của nhánh')
    if (store.get('goal') or {}).get('status') != rule['goal']:
        problems.append(f'trạng thái mục tiêu khác của nhánh ({rule["goal"]})')
    saved = run_report.get('saved') or []
    if _saved_ok(saved, 'maker') != makers:
        problems.append('thiếu đầu ra đã lưu của lượt làm')
    if _saved_ok(saved, 'reviewer') != reviewers:
        problems.append('thiếu đầu ra đã lưu của lượt review')
    if any(item.get('ok') is not True for item in saved):
        problems.append('có bằng chứng lưu lỗi')
    if rule['goal'] == 'succeeded' and not _saved_ok(saved, 'deliverable'):
        problems.append('thiếu file đích đã lưu')
    hashes = run_report.get('snapshot_hash_ok')
    hashes_good = (
        isinstance(hashes, list)
        and len(hashes) == reviewers
        and all(flag is True for flag in hashes)
    )
    if reviewers and not hashes_good:
        problems.append('ảnh chụp review chưa băm lại đúng cho mọi lượt review')
    return problems


def decide_acceptance(run_report: dict, fails: list, mode: str) -> tuple:
    """Verdict from the end evidence only, identical for real and dry runs. Any missing field
    counts as "not accepted": the check fails closed and never guesses a pass."""
    stopped = run_report.get('stopped')
    if stopped and not run_report.get('phase_B_started'):
        return 'stopped', [str(run_report['stopped'])]
    reasons = []
    if fails:
        reasons.append(f'{len(fails)} kiểm hỏng')
    if stopped:
        reasons.append('dừng sau khi việc nền đã bắt đầu: ' + str(stopped))
    phase_stop = (run_report.get('phase_B') or {}).get('stop')
    if phase_stop not in ('goal_succeeded', 'quiet', 'goal_paused'):
        reasons.append(f'giai đoạn việc nền dừng bất thường ({phase_stop})')
    ledger_status = run_report.get('ledger_status')
    if ledger_status != 'verified':
        reasons.append(f'sổ ở lần đọc cuối không xác minh được ({ledger_status})')
    final_counts = run_report.get('ledger_final_counts') or {}
    if not final_counts:
        reasons.append('không có số lượt cuối của sổ')
    if final_counts.get('not_ok'):
        reasons.append(f'lượt kết cục khác ok: {final_counts["not_ok"]}')
    if final_counts.get('tripwire'):
        reasons.append('chạm bẫy engine')
    turns_status = run_report.get('engine_turns_status')
    if turns_status != 'verified':
        reasons.append(f'sổ lượt engine của server không xác minh được ({turns_status})')
    if (run_report.get('restart') or {}).get('ok') is not True:
        reasons.append('dựng lại chưa kiểm hay có lượt mới')
    if (run_report.get('preserve') or {}).get('ok') is not True:
        reasons.append('bảo toàn bằng chứng lỗi')
    branch = run_report.get('branch')
    rule = BRANCH_RULES.get(branch)
    if rule is None:
        reasons.append(f'nhánh {branch} không phải kết cục hợp lệ')
    else:
        reasons.extend(_branch_problems(run_report, rule, final_counts))
    if reasons:
        return 'technical_failed', reasons
    return rule['result'], []


_SECRET_RE = re.compile(
    r'(?i)(sk-ant-[A-Za-z0-9_\-]+|bearer\s+[A-Za-z0-9._\-]+|'
    r'(?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|oauth[_-]?token)'
    r"[\"']?\s*[:=]\s*[\"']?[^\s\"',}]+)"
)


def redact(text: str) -> str:
    """Blank out keys and tokens so sandbox logs can be copied into the evidence folder."""
    return _SECRET_RE.sub('<redacted>', str(text or ''))


def _sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _xp(p) -> str:
    """Absolute path, in the \\\\?\\ long form on Windows so deep evidence trees stay usable."""
    absolute = os.path.abspath(str(p))
    long_prefix = '\\\\?\\'
    if os.name == 'nt' and not absolute.startswith(long_prefix):
        absolute = long_prefix + absolute
    return absolute


def _fresh_folder(parent: Path) -> Path:
    """`parent/sandbox`, or the first `sandbox-N` (N from 2) that does not exist yet."""
    candidate = parent / 'sandbox'
    suffix = 2
    while os.path.exists(_xp(candidate)):
        candidate = parent / f'sandbox-{suffix}'
        suffix += 1
    return candidate


def _create_exclusive(target, data: bytes) -> None:
    os.makedirs(_xp(Path(target).parent), exist_ok=True)
    with open(_xp(target), 'xb') as out:
        out.write(data)


def _digest(data: bytes) -> dict:
    return {'sha256': _sha_bytes(data), 'bytes': len(data)}


def _sqlite_snapshot(source: Path) -> bytes:
    """Bytes of a consistent read-only backup of `source`. The backup goes through a short temp
    file because SQLite does not accept the long-path form."""
    import tempfile

    handle, scratch = tempfile.mkstemp(prefix='a5bk-', suffix='.sqlite3')
    os.close(handle)
    try:
        reader = sqlite3.connect(Path(source).resolve().as_uri() + '?mode=ro', uri=True)
        try:
            writer = sqlite3.connect(scratch)
            try:
                reader.backup(writer)
            finally:
                writer.close()
        finally:
            reader.close()
        return Path(scratch).read_bytes()
    finally:
        with contextlib.suppress(OSError):
            os.remove(scratch)


def preserve_sandbox(src_root: Path, dest_root: Path, required=(), fault=None) -> dict:
    """Copy the evidence a reviewer needs into a NEW folder; nothing is ever overwritten.

    `fault(name)` returning true makes the copy of that item fail, for the tests.
    """
    src_root = Path(src_root)
    dest = _fresh_folder(Path(dest_root))
    records = []

    def attempt(name, source, copy):
        entry = {'name': name, 'ok': False}
        try:
            if fault and fault(name):
                raise OSError(f'lỗi giả lập khi chép {name}')
            if os.path.exists(_xp(source)):
                entry.update(ok=True, **(copy() or {}))
            else:
                needed = name in required
                entry.update(missing=True, ok=not needed, error='thiếu' if needed else '')
        except Exception as error:  # noqa: BLE001
            entry['error'] = _failure_text(error)
        records.append(entry)

    def copy_database(name):
        source = src_root / 'state' / name

        def run():
            data = _sqlite_snapshot(source)
            _create_exclusive(dest / 'state' / name, data)
            return _digest(data)

        attempt(name, source, run)

    def copy_file(name, source, target, transform=None):
        def run():
            with open(_xp(source), 'rb') as stream:
                data = stream.read()
            if transform:
                data = transform(data.decode('utf-8', errors='replace')).encode('utf-8')
            _create_exclusive(target, data)
            return _digest(data)

        attempt(name, source, run)

    os.makedirs(_xp(dest), exist_ok=False)
    state = src_root / 'state'
    for name in ('resonance.sqlite3', 'conversations.db'):
        copy_database(name)
    for name in ('usage.json', 'usage-events.jsonl', 'settings.json'):
        copy_file(name, state / name, dest / 'state' / name)
    for log in sorted(src_root.glob('server-*.log')):
        copy_file(log.name, log, dest / 'logs' / log.name, transform=redact)
    script = src_root / 'dry-script.json'
    if script.exists():
        copy_file('dry-script.json', script, dest / 'dry-script.json')
    brains = src_root / 'brains'
    if brains.exists():
        for found in sorted(brains.rglob('*')):
            if found.is_file():
                relative = found.relative_to(src_root).as_posix()
                copy_file(relative, found, dest / relative)
    seen = {entry['name'] for entry in records}
    for name in required:
        if name not in seen:
            seen.add(name)
            records.append({'name': name, 'ok': False, 'missing': True, 'error': 'thiếu'})
    return {'ok': all(entry['ok'] for entry in records), 'dest': str(dest), 'items': records}


def may_delete_sandbox(
    mode: str, acceptance: str, preserve: dict, src_root: Path, out_dir: Path
) -> bool:
    """A sandbox may go only after a non-real, technically clean pass whose evidence was saved and
    whose report folder lives outside it. Anything else is kept for a post-mortem."""
    try:
        report_inside = Path(out_dir).resolve().is_relative_to(Path(src_root).resolve())
    except Exception:  # noqa: BLE001
        report_inside = True
    if report_inside or mode == 'real':
        return False
    return acceptance == 'pending_content_review' and (preserve or {}).get('ok') is True


DRY_FAULTS = {
    'report_fault': 'report',
    'report_fault_technical': 'report',
    'recovery_fault': 'recovery',
}


def dry_fault(mode: str, scen: str):
    """Which finishing write to break for scenario `scen`; dry runs only."""
    if mode != 'dry':
        return None
    return DRY_FAULTS.get(scen)


_SUMMARY_KEYS = (
    'mode',
    'scenario',
    'acceptance',
    'branch',
    'model_turns',
    'ledger_status',
    'engine_turns_logged',
    'engine_turns_status',
    'sandbox_kept',
    'report_saved',
)


def _recovery_note(run_report: dict, src_root: Path, pres: dict) -> str:
    reasons = '; '.join(run_report.get('acceptance_why') or []) or '-'
    return (
        f'sandbox: {src_root}\n'
        f'bản sao bằng chứng: {pres.get("dest") or "(không có)"}\n'
        f'kết luận: {run_report.get("acceptance")}\n'
        f'lý do: {reasons}\n'
    )


def finalize_record(
    run_report: dict,
    mode: str,
    scen: str,
    src_root,
    out_dir,
    pres: dict,
    delete: bool,
    lc,
    fault=None,
) -> bool:
    """Write the final record. The verdict depends on that write: a report that could not be
    report_written can never come out as a pass. Returns True when the sandbox may be deleted."""
    import sys

    src_root = Path(src_root)
    out_dir = Path(out_dir)
    report_path = out_dir / f'a5-pilot-{mode}-{scen or "main"}.json'
    recovery_path = out_dir / 'a5-pilot-recovery.txt'
    retain_sandbox = not delete
    write_errors = []

    def put(path, text, kind):
        if fault == kind:
            raise PermissionError(f'lỗi giả lập khi ghi {path.name}')
        path.write_text(text, encoding='utf-8', newline='\n')

    def record_failure(step, error):
        message = f'không ghi được {step}: {_failure_text(error)}'
        if message not in write_errors:
            write_errors.append(message)
        earlier = [why for why in (run_report.get('acceptance_why') or []) if why != message]
        run_report['acceptance'] = 'technical_failed'
        run_report['acceptance_why'] = earlier + [message]
        run_report['record_errors'] = list(write_errors)

    def report_body():
        body = json.dumps(run_report, ensure_ascii=True, indent=2) + '\n'
        for private in (str(src_root), str(Path.home())):
            body = body.replace(json.dumps(private)[1:-1], '<path>')
        return body

    report_written = False
    for _round in range(2):
        run_report['sandbox_kept'] = retain_sandbox
        if retain_sandbox:
            try:
                put(recovery_path, _recovery_note(run_report, src_root, pres), 'recovery')
            except Exception as error:  # noqa: BLE001
                record_failure('file đường khôi phục', error)
        run_report['report_saved'] = True
        try:
            put(report_path, report_body(), 'report')
        except Exception as error:  # noqa: BLE001
            run_report['report_saved'] = False
            record_failure('báo cáo cuối', error)
            retain_sandbox = True
        else:
            report_written = True
            break
    run_report['sandbox_kept'] = retain_sandbox
    run_report['report_saved'] = report_written
    if write_errors:
        alarm = (
            f'KHÔNG GHI ĐƯỢC HỒ SƠ CUỐI: {"; ".join(write_errors)}'
            f' | kết luận: {run_report["acceptance"]} | sandbox giữ tại: {src_root}'
        )
        print(alarm)
        print(alarm, file=sys.stderr)
    if retain_sandbox:
        print('A5_PILOT_KEPT ' + str(src_root))
    summary = {key: run_report.get(key) for key in _SUMMARY_KEYS}
    print(
        ' '.join(
            (
                'A5_PILOT',
                json.dumps(summary, ensure_ascii=False),
                'PRESERVE',
                json.dumps((pres or {}).get('ok')),
                'LEDGER',
                json.dumps(lc, ensure_ascii=False),
            )
        )
    )
    return not retain_sandbox


def _git(root: Path, args: list, timeout: int):
    return subprocess.run(
        ['git', *args], cwd=str(root), capture_output=True, text=True, timeout=timeout
    )


def preflight_source(root: Path, approved_sha: str) -> dict:
    """Run before any model call is possible. HEAD has to be the approved commit and the tree has
    to be clean, or the evidence would not describe the code that was signed off."""
    out = {'ok': False, 'approved': approved_sha or '', 'head': '', 'dirty': None, 'why': ''}
    try:
        out['head'] = _git(root, ['rev-parse', 'HEAD'], 20).stdout.strip()
        status = _git(root, ['status', '--porcelain'], 60)
        if status.returncode != 0:
            raise RuntimeError('git status lỗi')
        out['dirty'] = [line for line in status.stdout.splitlines() if line.strip()][:50]
    except Exception as error:  # noqa: BLE001
        out['why'] = f'không đọc được git: {type(error).__name__}'
        return out
    head = out['head']
    if not approved_sha:
        out['why'] = 'thiếu SHA đã duyệt'
    elif head != approved_sha:
        out['why'] = f'HEAD {head[:12]} khác SHA đã duyệt {approved_sha[:12]}'
    elif out['dirty']:
        out['why'] = f'cây không sạch ({len(out["dirty"])} mục)'
    else:
        out['ok'] = True
    return out
