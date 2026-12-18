"""The COST-BEARING steps of the achieve pilot runner (third run), kept out of the script so that
negative cases can test them.

Review of the runner (P2-1): a failed check was only recorded, and the flow still started the
phase-2 server and granted the fix turn. The fix is a COST GATE inside the three operations that
can lead to a model call: starting the server (its tick is the schedule being accepted), sending a
chat message and pressing confirm. Once any check has failed, all three refuse, so no dispatch
branch (including one written later) can grant another call after a precondition broke.

P2-2: the notice of a phase must be a NEW message of exactly that phase: an outbox row with the
right goal, kind and revision, and an `outbox:<id>` message with a receipt inside the right
session of the person who gave the task. The outbox `delivered` flag alone is not enough."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time


class GateClosed(Exception):
    pass


# Records check results and owns the cost gate. A technical failure (host or runner) and a
# contract failure (script mismatch) both close the gate.
class Checks:
    def __init__(self, echo=print):
        self.log, self.fails, self.contract, self.echo = [], [], [], echo

    def check(self, name, cond, kind='technical') -> bool:
        self.echo(('ok   ' if cond else 'FAIL ') + name)
        self.log.append({'check': name, 'ok': bool(cond), 'kind': kind})
        if not cond:
            (self.contract if kind == 'contract' else self.fails).append(name)
        return bool(cond)

    def failures(self) -> list:
        return self.fails + self.contract

    def require(self, action: str) -> None:
        broken = self.failures()
        if broken:
            raise GateClosed(
                f'{action}: không làm vì đã có {len(broken)} kiểm hỏng (đầu tiên: {broken[0]})'
            )


# The real Naota server of the checkout. start() passes the cost gate before spawning;
# kill() does not, because stopping must always be allowed.
class Server:
    def __init__(
        self, *, root, port, base, env0, phase_ceiling, checks, cli='', popen=None, health=None
    ):
        self.root, self.port, self.base, self.env0 = root, port, base, env0
        self.phase_ceiling, self.checks, self.cli = phase_ceiling, checks, cli
        self.popen = popen or subprocess.Popen
        self.health = health or self._health
        self.n, self.proc, self.started = 0, None, []

    def _health(self) -> bool:
        import httpx

        try:
            return httpx.get(f'http://127.0.0.1:{self.port}/health', timeout=2).status_code == 200
        except Exception:  # noqa: BLE001
            return False

    def env_for(self, phase: int, tick_paused: bool, extra: dict) -> dict:
        env = {
            **self.env0,
            **extra,
            'NAOTA_PORT': str(self.port),
            'NAOTA_REQUIRE_LOGIN': '0',
            'PYTHONUTF8': '1',
            'NAOTA_RESONANCE_CALL_CEILING': str(self.phase_ceiling[phase]),
        }
        if self.cli:
            env['NAOTA_CLAUDE_CLI'] = self.cli
        if tick_paused:
            env['NAOTA_RESONANCE_TICK_PAUSED'] = '1'
        return env

    def start(self, phase: int, tick_paused: bool, extra: dict, wait_s=120):
        self.checks.require(
            f"dựng server giai đoạn {phase} ({'nhịp dừng' if tick_paused else 'nhịp chạy'})"
        )
        self.n += 1
        env = self.env_for(phase, tick_paused, extra)
        self.started.append(
            {
                'n': self.n,
                'phase': phase,
                'tick_paused': tick_paused,
                'call_ceiling': env['NAOTA_RESONANCE_CALL_CEILING'],
                'cli_pinned': bool(self.cli),
            }
        )
        log = open(os.path.join(str(self.base), f'server-{self.n}.log'), 'w', encoding='utf-8')
        flags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
        self.proc = self.popen(
            [sys.executable, 'server/main.py'],
            cwd=str(self.root),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
        started_at = time.time()
        while time.time() - started_at < wait_s:
            if self.proc.poll() is not None:
                raise RuntimeError(f'server thoát sớm, xem server-{self.n}.log')
            if self.health():
                return round(time.time() - started_at, 1)
            time.sleep(1)
        raise RuntimeError('server không lên kịp')

    def kill(self):
        if self.proc is None:
            return
        if os.name == 'nt' and hasattr(self.proc, 'pid') and self.popen is subprocess.Popen:
            subprocess.run(
                ['taskkill', '/PID', str(self.proc.pid), '/T', '/F'], capture_output=True
            )
        else:
            self.proc.kill()
        self.proc.wait(timeout=30)
        self.proc = None
        if self.popen is subprocess.Popen:
            time.sleep(2)


# One chat turn: cost gate first, then a ledger slot BEFORE sending. An error or a timeout still
# counts and is never retried; unclear outcomes close the gate instead of resending.
def chat_turn(checks, ledger, label, send):
    checks.require(f'gửi tin chat {label}')
    if not ledger.reserve(label):
        raise GateClosed(
            f'{label}: hết lượt chat đã duyệt ({ledger.used()}/{ledger.limit}), không gửi'
        )
    try:
        reply = send()
    except Exception as err:  # noqa: BLE001
        ledger.settle(label, f'error:{type(err).__name__}')
        raise GateClosed(
            f'{label}: lượt chat lỗi ({type(err).__name__}); đã tính vào hạn mức, không thử lại'
        )
    frame_types = reply[1] or []
    done = (reply[4] if len(reply) > 4 else None) or {}
    status = 'done' if frame_types and frame_types[-1] == 'turn_done' else 'incomplete'
    engine_state = done.get('engine_status')
    turn = done.get('turn_status')
    if status == 'done' and engine_state != 'ok':
        status = f"engine_{engine_state or 'missing'}"
    elif status == 'done' and turn != 'completed':
        status = f"turn_{turn or 'missing'}"
    ledger.settle(label, status)
    if status != 'done':
        checks.check(
            f"{label} engine chạy thành công và lượt hoàn tất (engine_status={engine_state!r}, turn_status={turn!r}, "
            f"{done.get('engine_error')!r}); turn_done một mình không chứng minh bộ não đã chạy",
            False,
        )
        exc = GateClosed(
            f'{label}: lượt chat kết thúc mà engine không chạy thành công ({status}); lỗi kỹ thuật, '
            'không đánh giá định tuyến, không gửi lại'
        )
        exc.result = reply
        raise exc
    return reply, status


# Simulates the user pressing the accept button for one criterion through the API.
def accept(checks, http, goal_id, view, criterion, tag='pilot3'):
    checks.require(f"bấm Đạt yêu cầu cho {criterion.get('id')}")
    return http(
        'POST',
        f'/goals/{goal_id}/feedback',
        json={
            'kind': 'outcome_accepted',
            'expected_revision': view['revision'],
            'criterion_id': criterion['id'],
            'artifact_ref': view.get('artifact_ref'),
            'idempotency_key': f"{tag}-accept-{goal_id}-{criterion['id']}",
        },
    )


def outbox_rows(raw_rows) -> list:
    collected = []
    for row in raw_rows:
        try:
            payload = json.loads(row[3] or '{}')
        except Exception:  # noqa: BLE001
            payload = {}
        collected.append(
            {
                'id': int(row[0]),
                'goal_id': row[1],
                'kind': row[2],
                'revision': payload.get('revision'),
                'delivered': row[4] is not None,
            }
        )
    return collected


# The notice for exactly this stage must reach exactly this session; an earlier revision or a
# different session does not count.
def stage_notice(rows, session_reports, goal_id, kind, revision) -> tuple:
    wanted = [
        row
        for row in rows
        if row['goal_id'] == goal_id and row['kind'] == kind and row['revision'] == revision
    ]
    if not wanted:
        return False, f'không có tin {kind} nào cho revision {revision}'
    for row in wanted:
        if not row['delivered']:
            return False, f"tin outbox:{row['id']} chưa giao"
        key = f"outbox:{row['id']}"
        matches = [
            entry
            for entry in session_reports
            if entry.get('report') == key and entry.get('goal_id') == goal_id
        ]
        if not matches:
            return False, f'tin {key} không có trong phiên người giao việc'
        if not all(entry.get('receipt') for entry in matches):
            return False, f'tin {key} trong phiên không có biên nhận của host'
    return True, f'{len(wanted)} tin {kind} của revision {revision} có trong phiên, có biên nhận'


# Keep every background output of a goal verbatim so a reviewer can read it later. If any copy
# fails, or an action reports success but the file is missing, return ok=False so the runner
# KEEPS the sandbox.
def preserve_work_outputs(store, principal, goal_id, deliv, out_path, preserve):
    import os as _os
    from pathlib import Path as _P

    collected, ok = [], True
    goal_before = store.get(principal, goal_id)
    root = (
        _P(goal_before.output_root)
        if goal_before is not None and getattr(goal_before, 'output_root', '')
        else None
    )
    published_info = store.published(principal, goal_id, deliv) or {}
    events = [
        {'kind': err.get('kind'), 'revision': err.get('revision'), 'payload': err.get('payload')}
        for err in store.events(principal, goal_id)
        if str(err.get('kind') or '').startswith(('publish', 'artifact_'))
    ]
    visited = set()

    def _save(src, label, record):
        nonlocal ok
        if not out_path:
            record['saved'] = {'ok': False, 'why': 'thiếu nơi lưu báo cáo'}
            ok = False
            return
        record['saved'] = preserve(src, label)
        ok = ok and record['saved'].get('ok') is True

    for act in [entry for entry in store.actions(principal, goal_id) if entry['kind'] == 'work']:
        row = act.get('receipt') or {}
        candidates = [_P(row['output_ref'])] if row.get('output_ref') else []
        if root is not None:
            candidates.append(root / f"{act['id']}.md")
        found = next((c for c in candidates if c.is_file()), None)
        verified = act['status'] == 'succeeded' and bool(row.get('output_ref'))
        record = {
            'action': act['id'],
            'revision': act['revision'],
            'status': act['status'],
            'verified': verified,
            'receipt_output_sha256': row.get('output_sha256'),
            'published': bool(published_info)
            and published_info.get('sha256') == row.get('output_sha256'),
        }
        if found is not None:
            visited.add(_os.path.normcase(str(found.resolve())))
            _save(
                found,
                f"work-r{act['revision']}-{act['id'][-8:]}" + ('' if verified else '-unverified'),
                record,
            )
        elif act['status'] == 'succeeded':
            record['saved'] = {'ok': False, 'why': 'action succeeded mà không thấy file đầu ra'}
            ok = False
        collected.append(record)
    if root is not None and root.is_dir():
        for found in sorted(root.glob('*.md')):
            if _os.path.normcase(str(found.resolve())) in visited:
                continue
            record = {'action': None, 'file': found.name, 'status': 'orphan', 'verified': False}
            _save(found, f'work-orphan-{found.stem[-8:]}-unverified', record)
            collected.append(record)
    return {
        'items': collected,
        'publish_events': events,
        'published_sha256': published_info.get('sha256'),
    }, ok


# Receipt contract for every background work turn; a missing field is never treated as correct.
def work_receipt_ok(receipt, expected: dict) -> tuple:
    row = receipt or {}
    engine_state = row.get('engine') or {}
    want_p, want_m = (
        str((expected or {}).get('provider') or ''),
        str((expected or {}).get('model') or ''),
    )
    if row.get('status') != 'succeeded':
        return False, f"status {row.get('status')!r}"
    if not want_p or not want_m:
        return False, 'thiếu engine đã duyệt để đối chiếu'
    if not (engine_state.get('provider') == engine_state.get('requested_provider') == want_p):
        return (
            False,
            f"provider {engine_state.get('provider')!r}/{engine_state.get('requested_provider')!r}, duyệt {want_p!r}",
        )
    if not (engine_state.get('model') == engine_state.get('requested_model') == want_m):
        return (
            False,
            f"model {engine_state.get('model')!r}/{engine_state.get('requested_model')!r}, duyệt {want_m!r}",
        )
    if not isinstance(row.get('tool_calls_observed'), int) or row.get('tool_calls_observed') != 0:
        return False, f"tool_calls_observed {row.get('tool_calls_observed')!r}"
    return True, 'đúng engine đã duyệt, không gọi công cụ'


# Contract for a stage that has a chat adoption note: tells a useless redo apart from real
# progress.
def adoption_contract(acts, ceiling_left, expected: dict) -> tuple:
    if not acts:
        return True, 'bản tiếp nhận đủ phần khách quan: không có lượt việc nền viết lại'
    why = [str((act.get('intent') or {}).get('last_verdict') or '') for act in acts]
    rec = [work_receipt_ok(act.get('receipt'), expected) for act in acts]
    ok = (
        len(acts) <= int(ceiling_left)
        and all(w == 'not_met' for w in why)
        and all(entry[0] for entry in rec)
    )
    return ok, (
        f'bản tiếp nhận chưa đạt: việc nền sửa vì not_met ({len(acts)}/{ceiling_left} lượt, lý do {why}), '
        f'receipt: {[entry[1] for entry in rec]}'
    )
