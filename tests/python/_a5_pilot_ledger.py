"""Shared helpers of the A5 pilot runner: the per-role call ledger, matching call outcomes against
the host's own error rules, the final verdict, evidence preservation and the pre-run source check.
Used by `_a5_pilot_server.py`, `test_resonance_a5_pilot.py` and `test_resonance_a5_pilot_gate.py`.

The ledger is one JSON file {"run_id", "caps": {"maker", "reviewer", "total"}, "calls": [...],
"events": [...]}, written with fsync and then os.replace. Every engine call of a background job
(one engine build for one make or review turn) RESERVES its slot in the ledger BEFORE the engine
is built. The outcome follows the host's rules (`GoalDeps._ask`): an `error` frame, a `final`
with `is_error` or `dua_token`, a tool call in a text-only turn, empty or oversized output, a
login-error notice, an exception, a cancel, a missing end frame, plus the final verdict of `_ask`
itself. `ok` is only provisional: a later error lowers it and nothing ever raises an error back
to `ok`. Every outcome other than `ok`, and every reserved call without an outcome, CLOSES the
ledger (it still counts as a call). A ledger that cannot be read or has a wrong shape grants no
call and is NOT overwritten. A refused attempt is logged as a `refused` event, not as a call."""

import asyncio
import contextvars
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

ROLES = ('maker', 'reviewer')
_STATUS_RE = re.compile(r'^[a-z][a-z_]{0,39}$')

CURRENT_CALL = contextvars.ContextVar('a5_pilot_call', default=0)


# Per-role call ledger persisted to disk, so the pilot can prove after the fact how many
# model calls each role really made and how each one ended.
class RoleLedger:
    def __init__(self, path, phase_caps: dict):
        self.path = Path(path)
        self.phase_caps = dict(phase_caps or {})

    def write(self, ledger_doc: dict) -> None:
        tmp_path = self.path.with_suffix(self.path.suffix + '.tmp')
        with open(tmp_path, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(json.dumps(ledger_doc, ensure_ascii=False, indent=1))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, self.path)

    def load(self) -> tuple:
        try:
            ledger_doc = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as e:
            return None, f'ledger_unreadable: {type(e).__name__}'
        call_list = ledger_doc.get('calls') if isinstance(ledger_doc, dict) else None
        caps = ledger_doc.get('caps') if isinstance(ledger_doc, dict) else None
        if (
            not isinstance(call_list, list)
            or not isinstance(caps, dict)
            or not isinstance(ledger_doc.get('events'), list)
            or not all(
                type(caps.get(k)) is int and caps[k] >= 0 for k in ('maker', 'reviewer', 'total')
            )
        ):
            return None, 'ledger_bad_shape'
        for idx, call in enumerate(call_list, 1):
            if (
                not isinstance(call, dict)
                or call.get('n') != idx
                or call.get('role') not in ROLES
                or not isinstance(call.get('status'), str)
                or not _STATUS_RE.match(call['status'])
            ):
                return None, f'ledger_bad_call_{idx}'
        return ledger_doc, ''

    def event(self, ledger_doc: dict, kind: str, **kw) -> None:
        ledger_doc['events'].append({'kind': kind, 'at': time.time(), 'pid': os.getpid(), **kw})

    # A slot is booked on disk BEFORE the engine is built; a blocked role gets (0, reason) and
    # must never reach the real model.
    def reserve(self, role: str) -> tuple:
        ledger_doc, problem = self.load()
        if problem:
            return 0, problem
        why = ''
        if role not in ROLES:
            why = 'role_other'
        elif any(call['status'] == 'reserved' for call in ledger_doc['calls']):
            why = 'reserved_without_outcome'
        elif any(call['status'] != 'ok' for call in ledger_doc['calls']):
            why = 'halted_after_' + next(
                call['status'] for call in ledger_doc['calls'] if call['status'] != 'ok'
            )
        else:
            used = sum(1 for call in ledger_doc['calls'] if call['role'] == role)
            if used >= int(self.phase_caps.get(role, 0)) or used >= int(
                ledger_doc['caps'].get(role, 0)
            ):
                why = f'cap_{role}'
            elif len(ledger_doc['calls']) >= int(ledger_doc['caps']['total']):
                why = 'cap_total'
        if why:
            self.event(ledger_doc, 'refused', role=role, why=why, phase_caps=self.phase_caps)
            self.write(ledger_doc)
            return 0, why
        call_no = len(ledger_doc['calls']) + 1
        ledger_doc['calls'].append(
            {
                'n': call_no,
                'role': role,
                'status': 'reserved',
                'at': time.time(),
                'pid': os.getpid(),
            }
        )
        self.write(ledger_doc)
        return call_no, ''

    # Closing a call twice must change nothing, otherwise a late cleanup could overwrite the outcome.
    def settle(self, call_no: int, status: str, **kw) -> None:
        ledger_doc, problem = self.load()
        if problem or not _STATUS_RE.match(str(status)) or status == 'reserved':
            return
        dirty = False
        for call in ledger_doc['calls']:
            if call['n'] == call_no and call['status'] == 'reserved':
                call.update(status=status, settled_at=time.time(), **kw)
                dirty = True
        if dirty:
            self.write(ledger_doc)

    # Errors outrank an earlier success: the first error is kept, and an error is never upgraded
    # back to ok or swapped for a different error.
    def mark_bad(self, call_no: int, status: str, **kw) -> None:
        if status in ('ok', 'reserved') or not _STATUS_RE.match(str(status)):
            return
        ledger_doc, problem = self.load()
        if problem:
            return
        dirty = False
        for call in ledger_doc['calls']:
            if call['n'] == call_no and call['status'] in ('reserved', 'ok'):
                if call['status'] == 'ok':
                    kw = {**kw, 'downgraded_from': 'ok'}
                call.update(status=status, settled_at=time.time(), **kw)
                dirty = True
        if dirty:
            self.write(ledger_doc)

    def note(self, call_no: int, **kw) -> None:
        ledger_doc, problem = self.load()
        if problem:
            return
        for call in ledger_doc['calls']:
            if call['n'] == call_no:
                call.update(**kw)
        self.write(ledger_doc)

    def tripwire(self, role: str) -> None:
        ledger_doc, problem = self.load()
        if not problem:
            self.event(ledger_doc, 'tripwire', role=role)
            self.write(ledger_doc)


# Mirrors the host's rule for the final text frame (empty, too long, or a login-failure
# message counts as an error), so the pilot judges a call the same way production does.
def host_text_verdict(text: str) -> str:
    t = str(text or '')
    if not t.strip():
        return 'empty_output'
    try:
        import resonance as _R

        if len(t) > int(_R.OUTPUT_MAX_CHARS):
            return 'output_too_large'
    except Exception:  # noqa: BLE001
        pass
    try:
        import aux_engine as _A

        if _A.final_loi_dang_nhap(t):
            return 'engine_auth'
    except Exception:  # noqa: BLE001
        pass
    return 'ok'


# Wraps one call's engine and applies the host's failure rules to every frame it yields.
# Every outcome counts against the budget; any outcome other than ok closes the ledger.
class Counted:
    def __init__(self, inner, ledger: RoleLedger, call_no: int, text_verdict=host_text_verdict):
        object.__setattr__(self, 'inner', inner)
        object.__setattr__(self, 'ledger', ledger)
        object.__setattr__(self, 'n', call_no)
        object.__setattr__(self, 'text_verdict', text_verdict)

    def __getattr__(self, k):
        return getattr(self.inner, k)

    def __setattr__(self, k, new_value):
        setattr(self.inner, k, new_value)

    async def query(self, prompt):
        state = {'seen': False, 'tools': 0, 'ok': False, 'at_yield': False}

        def fail(status, **kw):
            self.ledger.mark_bad(self.n, status, **kw)
            state['seen'] = True

        try:
            async for stream_event in self.inner.query(prompt):
                t = stream_event.get('type') if isinstance(stream_event, dict) else None
                if t == 'tool_call':
                    state['tools'] += 1
                    fail('tool_call_in_text_only')
                elif t == 'error':
                    fail('engine_error', error=str(stream_event.get('content') or '')[:300])
                elif t == 'final':
                    if stream_event.get('dua_token'):
                        fail('engine_session_race')
                    elif stream_event.get('is_error'):
                        fail(
                            'engine_result_error',
                            subtype=str(stream_event.get('subtype') or '')[:60],
                        )
                    elif state['tools']:
                        fail('tool_call_in_text_only')
                    else:
                        new_value = self.text_verdict(stream_event.get('content') or '')
                        if new_value == 'ok':
                            self.ledger.settle(
                                self.n,
                                'ok',
                                **{
                                    k: stream_event.get(k)
                                    for k in ('tokens_in', 'tokens_out')
                                    if stream_event.get(k) is not None
                                },
                            )
                            state['seen'] = state['ok'] = True
                        else:
                            fail(new_value)
                state['at_yield'] = True
                yield stream_event
                state['at_yield'] = False
        except (asyncio.CancelledError, GeneratorExit) as e:
            if state['at_yield'] and state['seen']:
                raise
            if state['at_yield']:
                fail('no_final')
            else:
                fail('cancelled' if isinstance(e, asyncio.CancelledError) else 'no_final')
            raise
        except Exception as e:  # noqa: BLE001
            fail('exception', error=f'{type(e).__name__}: {str(e)[:200]}')
            raise
        if not state['seen']:
            fail('no_final')


# Reserve first, build second: a blocked role must not call real_factory at all.
def wrap_factory(real_factory, ledger: RoleLedger, role_of, text_verdict=host_text_verdict):
    def factory(system_prompt, tag='resonance'):
        role = role_of(system_prompt)
        call_no, why = ledger.reserve(role)
        if not call_no:
            return None, {'blocked': f'pilot_ledger:{why}'}
        CURRENT_CALL.set(call_no)
        try:
            engine_obj, info = real_factory(system_prompt, tag)
        except Exception as e:  # noqa: BLE001
            ledger.mark_bad(call_no, 'not_built', error=f'{type(e).__name__}: {str(e)[:200]}')
            raise
        if engine_obj is None:
            ledger.mark_bad(
                call_no,
                'not_built',
                info={k: str(new_value)[:200] for k, new_value in (info or {}).items()},
            )
            return None, info
        ledger.note(
            call_no,
            engine={k: (info or {}).get(k) for k in ('provider', 'model') if (info or {}).get(k)},
        )
        return Counted(engine_obj, ledger, call_no, text_verdict), info

    return factory


# Second layer: the host's final verdict can still be a failure after the engine looked fine,
# and that must downgrade the ledger row of the call that was just built.
def wrap_ask(orig_ask, ledger: RoleLedger):
    async def ask(self, system_prompt, prompt):
        call_token = CURRENT_CALL.set(0)
        try:
            try:
                reply = await orig_ask(self, system_prompt, prompt)
            except asyncio.CancelledError:
                call_no = CURRENT_CALL.get()
                if call_no:
                    ledger.mark_bad(call_no, 'cancelled')
                raise
            except Exception as e:  # noqa: BLE001
                call_no = CURRENT_CALL.get()
                if call_no:
                    ledger.mark_bad(
                        call_no, 'exception', error=f'{type(e).__name__}: {str(e)[:200]}'
                    )
                raise
            call_no = CURRENT_CALL.get()
            code = str(getattr(reply, 'error_code', '') or '')
            if call_no and getattr(reply, 'called', False) and code:
                ledger.mark_bad(
                    call_no, 'host_' + re.sub(r'[^a-z_]', '_', code.lower())[:34], host_error=code
                )
            return reply
        finally:
            CURRENT_CALL.reset(call_token)

    return ask


def ledger_counts(ledger_doc: dict) -> dict:
    call_list = ledger_doc['calls']
    return {
        'maker': sum(1 for call in call_list if call['role'] == 'maker'),
        'reviewer': sum(1 for call in call_list if call['role'] == 'reviewer'),
        'total': len(call_list),
        'not_ok': [call['status'] for call in call_list if call['status'] != 'ok'],
        'not_ok_roles': [call['role'] for call in call_list if call['status'] != 'ok'],
        'refused': [e.get('why') for e in ledger_doc['events'] if e.get('kind') == 'refused'],
        'tripwire': sum(1 for e in ledger_doc['events'] if e.get('kind') == 'tripwire'),
    }


# Which branch actually happened, read from the store and the ledger rather than forced by the
# runner; equivalent signals (host refunds a call, engine blocked) map to the same branch.
def classify(
    status: str,
    verdicts: list,
    work: list,
    refused: list,
    block_reason: str = '',
    reviewer_failed: bool = False,
) -> str:
    if any(w != 'succeeded' for w in work[:1]):
        return 'maker_error'
    if reviewer_failed:
        return 'reviewer_error'
    if status == 'succeeded' and verdicts == ['pass']:
        return 'pass_first'
    if status == 'succeeded' and verdicts == ['needs_changes', 'pass']:
        return 'one_fix_then_pass'
    if verdicts[:2] == ['needs_changes', 'needs_changes'] and (
        any(str(r).startswith('cap_') for r in refused)
        or block_reason in ('budget', 'engine_blocked')
    ):
        return 'pilot_cap_after_two_reviews'
    if verdicts and verdicts[-1] == 'unknown':
        return 'review_unknown'
    if not verdicts and work and work[0] == 'succeeded':
        return 'maker_not_met'
    if not verdicts:
        return 'no_review'
    return 'other'


BRANCH_RULES = {
    'pass_first': {'calls': (1, 1), 'goal': 'succeeded', 'result': 'pending_content_review'},
    'one_fix_then_pass': {'calls': (2, 2), 'goal': 'succeeded', 'result': 'pending_content_review'},
    'pilot_cap_after_two_reviews': {
        'calls': (2, 2),
        'goal': 'active',
        'result': 'business_incomplete',
    },
    'review_unknown': {'calls': (1, 1), 'goal': 'active', 'result': 'business_incomplete'},
    'maker_not_met': {'calls': (1, 0), 'goal': 'active', 'result': 'business_incomplete'},
}
EXIT_CODES = {'pending_content_review': 0, 'business_incomplete': 2}


# Verdict comes only from end evidence, with the same rule for real and dry runs. A missing
# field means "not accepted" (fail closed), never an inferred pass.
def decide_acceptance(run_report: dict, fails: list, mode: str) -> tuple:
    why = []
    started = bool(run_report.get('phase_B_started'))
    if run_report.get('stopped') and not started:
        return 'stopped', [str(run_report['stopped'])]
    if fails:
        why.append(f'{len(fails)} kiểm hỏng')
    if run_report.get('stopped'):
        why.append('dừng sau khi việc nền đã bắt đầu: ' + str(run_report['stopped']))
    stop = (run_report.get('phase_B') or {}).get('stop')
    if stop not in ('goal_succeeded', 'quiet', 'goal_paused'):
        why.append(f'giai đoạn việc nền dừng bất thường ({stop})')
    if run_report.get('ledger_status') != 'verified':
        why.append(f"sổ ở lần đọc cuối không xác minh được ({run_report.get('ledger_status')})")
    lc = run_report.get('ledger_final_counts') or {}
    if not lc:
        why.append('không có số lượt cuối của sổ')
    if lc.get('not_ok'):
        why.append(f"lượt kết cục khác ok: {lc['not_ok']}")
    if lc.get('tripwire'):
        why.append('chạm bẫy engine')
    if run_report.get('engine_turns_status') != 'verified':
        why.append(
            f"sổ lượt engine của server không xác minh được ({run_report.get('engine_turns_status')})"
        )
    rs = run_report.get('restart') or {}
    if rs.get('ok') is not True:
        why.append('dựng lại chưa kiểm hay có lượt mới')
    if (run_report.get('preserve') or {}).get('ok') is not True:
        why.append('bảo toàn bằng chứng lỗi')
    branch = run_report.get('branch')
    branch_rule = BRANCH_RULES.get(branch)
    if branch_rule is None:
        why.append(f'nhánh {branch} không phải kết cục hợp lệ')
    else:
        maker_calls, reviewer_calls = branch_rule['calls']
        if (lc.get('maker'), lc.get('reviewer')) != (maker_calls, reviewer_calls):
            why.append(
                f"sổ ({lc.get('maker')}, {lc.get('reviewer')}) khác số của nhánh ({maker_calls}, {reviewer_calls})"
            )
        tc = (run_report.get('store_B') or {}).get('team_calls') or {}
        if ((tc.get('maker') or {}).get('used'), (tc.get('reviewer') or {}).get('used')) != (
            maker_calls,
            reviewer_calls,
        ):
            why.append('sổ vai của kho khác số của nhánh')
        if ((run_report.get('store_B') or {}).get('goal') or {}).get('status') != branch_rule[
            'goal'
        ]:
            why.append(f"trạng thái mục tiêu khác của nhánh ({branch_rule['goal']})")
        written = run_report.get('saved') or []
        if (
            sum(
                1
                for path_text in written
                if path_text.get('role') == 'maker' and path_text.get('ok') is True
            )
            != maker_calls
        ):
            why.append('thiếu đầu ra đã lưu của lượt làm')
        if (
            sum(
                1
                for path_text in written
                if path_text.get('role') == 'reviewer' and path_text.get('ok') is True
            )
            != reviewer_calls
        ):
            why.append('thiếu đầu ra đã lưu của lượt review')
        if any(path_text.get('ok') is not True for path_text in written):
            why.append('có bằng chứng lưu lỗi')
        if branch_rule['goal'] == 'succeeded' and not any(
            path_text.get('role') == 'deliverable' and path_text.get('ok') is True
            for path_text in written
        ):
            why.append('thiếu file đích đã lưu')
        snap = run_report.get('snapshot_hash_ok')
        if reviewer_calls and not (
            isinstance(snap, list) and len(snap) == reviewer_calls and all(x is True for x in snap)
        ):
            why.append('ảnh chụp review chưa băm lại đúng cho mọi lượt review')
    if why:
        return 'technical_failed', why
    return branch_rule['result'], []


_SECRET_RE = re.compile(
    r'(?i)(sk-ant-[A-Za-z0-9_\-]+|bearer\s+[A-Za-z0-9._\-]+|'
    r'(?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|oauth[_-]?token)'
    r"[\"']?\s*[:=]\s*[\"']?[^\s\"',}]+)"
)


# Keys and tokens must not leak from sandbox logs into the evidence folder.
def redact(text: str) -> str:
    return _SECRET_RE.sub('<redacted>', str(text or ''))


def _sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# Long-path form on Windows so deep evidence folders do not hit the 260 character limit.
def _xp(p) -> str:
    path_text = os.path.abspath(str(p))
    if os.name == 'nt' and not path_text.startswith('\\\\?\\'):
        return '\\\\?\\' + path_text
    return path_text


# Copy the evidence needed for review into a NEW folder, never overwriting anything. `fault`
# lets tests simulate a copy failure for a given item.
def preserve_sandbox(src_root: Path, dest_root: Path, required=(), fault=None) -> dict:
    import tempfile

    src_root, dest_root = Path(src_root), Path(dest_root)
    dest = dest_root / 'sandbox'
    idx = 2
    while os.path.exists(_xp(dest)):
        dest = dest_root / f'sandbox-{idx}'
        idx += 1
    results = []

    def rec(name, src, fn):
        it = {'name': name, 'ok': False}
        try:
            if fault and fault(name):
                raise OSError(f'lỗi giả lập khi chép {name}')
            if not os.path.exists(_xp(src)):
                it.update(
                    missing=True,
                    ok=name not in required,
                    error='' if name not in required else 'thiếu',
                )
            else:
                out = fn()
                it.update(ok=True, **(out or {}))
        except Exception as e:  # noqa: BLE001
            it['error'] = f'{type(e).__name__}: {str(e)[:200]}'
        results.append(it)

    def write_new(d, data: bytes):
        os.makedirs(_xp(Path(d).parent), exist_ok=True)
        with open(_xp(d), 'xb') as handle:
            handle.write(data)

    # SQLite cannot use the long-path form, so back up to a short temp file and copy the bytes.
    def sqlite_copy(name):
        src = src_root / 'state' / name

        def fn():
            fd, tmp_path = tempfile.mkstemp(prefix='a5bk-', suffix='.sqlite3')
            os.close(fd)
            try:
                path_text = sqlite3.connect(Path(src).resolve().as_uri() + '?mode=ro', uri=True)
                try:
                    t = sqlite3.connect(tmp_path)
                    try:
                        path_text.backup(t)
                    finally:
                        t.close()
                finally:
                    path_text.close()
                data = Path(tmp_path).read_bytes()
            finally:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            write_new(dest / 'state' / name, data)
            return {'sha256': _sha_bytes(data), 'bytes': len(data)}

        rec(name, src, fn)

    def file_copy(name, src, d, transform=None):
        def fn():
            with open(_xp(src), 'rb') as handle:
                data = handle.read()
            if transform:
                data = transform(data.decode('utf-8', errors='replace')).encode('utf-8')
            write_new(d, data)
            return {'sha256': _sha_bytes(data), 'bytes': len(data)}

        rec(name, src, fn)

    os.makedirs(_xp(dest), exist_ok=False)
    for name in ('resonance.sqlite3', 'conversations.db'):
        sqlite_copy(name)
    for name in ('usage.json', 'usage-events.jsonl', 'settings.json'):
        file_copy(name, src_root / 'state' / name, dest / 'state' / name)
    for log in sorted(src_root.glob('server-*.log')):
        file_copy(log.name, log, dest / 'logs' / log.name, transform=redact)
    if (src_root / 'dry-script.json').exists():
        file_copy('dry-script.json', src_root / 'dry-script.json', dest / 'dry-script.json')
    brains = src_root / 'brains'
    if brains.exists():
        for p in sorted(brains.rglob('*')):
            if p.is_file():
                rel = p.relative_to(src_root).as_posix()
                file_copy(rel, p, dest / rel)
    for name in required:
        if not any(it['name'] == name for it in results):
            results.append({'name': name, 'ok': False, 'missing': True, 'error': 'thiếu'})
    return {'ok': all(it['ok'] for it in results), 'dest': str(dest), 'items': results}


# Only a real, fully technical pass with preserved evidence and a report folder outside the
# sandbox may be cleaned up; in every other case keep it for post-mortem.
def may_delete_sandbox(
    mode: str, acceptance: str, preserve: dict, src_root: Path, out_dir: Path
) -> bool:
    try:
        inside = Path(out_dir).resolve().is_relative_to(Path(src_root).resolve())
    except Exception:  # noqa: BLE001
        inside = True
    return (
        mode != 'real'
        and acceptance == 'pending_content_review'
        and (preserve or {}).get('ok') is True
        and not inside
    )


DRY_FAULTS = {
    'report_fault': 'report',
    'report_fault_technical': 'report',
    'recovery_fault': 'recovery',
}


# Dry-run only: injects a write failure in the finishing phase for the named scenario.
def dry_fault(mode: str, scen: str):
    return DRY_FAULTS.get(scen) if mode == 'dry' else None


# Writes the final record and settles the verdict by whether the write succeeded, so a report
# that could not be saved cannot be reported as a pass.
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
    import sys as _sys

    src_root, out_dir = Path(src_root), Path(out_dir)
    report = out_dir / f"a5-pilot-{mode}-{scen or 'main'}.json"
    recovery = out_dir / 'a5-pilot-recovery.txt'
    retain = not delete
    errors = []

    def write(path, text, kind):
        if fault == kind:
            raise PermissionError(f'lỗi giả lập khi ghi {path.name}')
        path.write_text(text, encoding='utf-8', newline='\n')

    def downgrade(step, e):
        message = f'không ghi được {step}: {type(e).__name__}: {str(e)[:200]}'
        if message not in errors:
            errors.append(message)
        run_report['acceptance'] = 'technical_failed'
        run_report['acceptance_why'] = [
            w for w in (run_report.get('acceptance_why') or []) if w != message
        ] + [message]
        run_report['record_errors'] = list(errors)

    def report_text():
        txt = json.dumps(run_report, ensure_ascii=True, indent=2) + '\n'
        for secret in (str(src_root), str(Path.home())):
            txt = txt.replace(json.dumps(secret)[1:-1], '<path>')
        return txt

    written = False
    for _attempt in range(2):
        run_report['sandbox_kept'] = retain
        if retain:
            try:
                write(
                    recovery,
                    f"sandbox: {src_root}\nbản sao bằng chứng: {pres.get('dest') or '(không có)'}\n"
                    f"kết luận: {run_report.get('acceptance')}\nlý do: "
                    f"{'; '.join(run_report.get('acceptance_why') or []) or '-'}\n",
                    'recovery',
                )
            except Exception as e:  # noqa: BLE001
                downgrade('file đường khôi phục', e)
        run_report['report_saved'] = True
        try:
            write(report, report_text(), 'report')
            written = True
            break
        except Exception as e:  # noqa: BLE001
            run_report['report_saved'] = False
            downgrade('báo cáo cuối', e)
            retain = True
    run_report['sandbox_kept'] = retain
    run_report['report_saved'] = written
    if errors:
        line = (
            'KHÔNG GHI ĐƯỢC HỒ SƠ CUỐI: '
            + '; '.join(errors)
            + f" | kết luận: {run_report['acceptance']} | "
            f"sandbox giữ tại: {src_root}"
        )
        print(line)
        print(line, file=_sys.stderr)
    if retain:
        print('A5_PILOT_KEPT ' + str(src_root))
    print(
        'A5_PILOT '
        + json.dumps(
            {
                k: run_report.get(k)
                for k in (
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
            },
            ensure_ascii=False,
        )
        + ' PRESERVE '
        + json.dumps((pres or {}).get('ok'))
        + ' LEDGER '
        + json.dumps(lc, ensure_ascii=False)
    )
    return not retain


# Runs before any model call can happen: HEAD must be the approved SHA and the tree fully clean,
# otherwise the evidence would not describe the code that was approved.
def preflight_source(root: Path, approved_sha: str) -> dict:
    out = {'ok': False, 'approved': approved_sha or '', 'head': '', 'dirty': None, 'why': ''}
    try:
        out['head'] = subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=str(root), capture_output=True, text=True, timeout=20
        ).stdout.strip()
        por = subprocess.run(
            ['git', 'status', '--porcelain'],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if por.returncode != 0:
            raise RuntimeError('git status lỗi')
        lines = [ln for ln in por.stdout.splitlines() if ln.strip()]
        out['dirty'] = lines[:50]
    except Exception as e:  # noqa: BLE001
        out['why'] = f'không đọc được git: {type(e).__name__}'
        return out
    if not approved_sha:
        out['why'] = 'thiếu SHA đã duyệt'
    elif out['head'] != approved_sha:
        out['why'] = f"HEAD {out['head'][:12]} khác SHA đã duyệt {approved_sha[:12]}"
    elif out['dirty']:
        out['why'] = f"cây không sạch ({len(out['dirty'])} mục)"
    else:
        out['ok'] = True
    return out
