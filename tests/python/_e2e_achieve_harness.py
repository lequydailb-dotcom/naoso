"""Steps of the third achieve pilot run that can SPEND MONEY, pulled out of the runner script so
negative tests can exercise them directly.

Runner review P2-1: a failed check used to be written down while the flow carried on, started the
phase-2 server and granted the fix turn anyway. The cure is a COST GATE in the three operations
that can end in a model call: starting the server (its tick accepts the schedule), sending a chat
message and pressing confirm. After any failed check all three refuse, so no branch of the flow,
present or future, can buy another call once a precondition has broken.

P2-2: a phase notice only counts if it is a NEW message of exactly that phase. That means an
outbox row with the right goal, kind and revision, plus an `outbox:<id>` message carrying a
receipt in the right session of the person who handed out the task. The outbox `delivered` flag
on its own proves nothing.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time


class GateClosed(Exception):
    """Raised when a costly step is refused because a check already failed."""


class Checks:
    """Collects check results and owns the cost gate. Technical failures (host or runner) and
    contract failures (script mismatch) both shut the gate."""

    def __init__(self, echo=print):
        self.log = []
        self.fails = []
        self.contract = []
        self.echo = echo

    def check(self, name, cond, kind='technical') -> bool:
        passed = bool(cond)
        self.echo(f'{"ok  " if passed else "FAIL"} {name}')
        self.log.append({'check': name, 'ok': passed, 'kind': kind})
        if not passed:
            bucket = self.contract if kind == 'contract' else self.fails
            bucket.append(name)
        return passed

    def failures(self) -> list:
        return self.fails + self.contract

    def require(self, action: str) -> None:
        """Raise GateClosed unless every check so far has passed."""
        failed = self.failures()
        if not failed:
            return
        raise GateClosed(
            f'{action}: không làm vì đã có {len(failed)} kiểm hỏng (đầu tiên: {failed[0]})'
        )


def _probe_health(port) -> bool:
    import httpx

    try:
        reply = httpx.get(f'http://127.0.0.1:{port}/health', timeout=2)
    except Exception:  # noqa: BLE001
        return False
    return reply.status_code == 200


class Server:
    """The checkout's real Naota server. start() goes through the cost gate before spawning;
    kill() does not, since stopping has to be possible at any time."""

    def __init__(
        self, *, root, port, base, env0, phase_ceiling, checks, cli='', popen=None, health=None
    ):
        self.root = root
        self.port = port
        self.base = base
        self.env0 = env0
        self.phase_ceiling = phase_ceiling
        self.checks = checks
        self.cli = cli
        self.popen = popen or subprocess.Popen
        self.health = health or (lambda: _probe_health(self.port))
        self.n = 0
        self.proc = None
        self.started = []

    def _real_process(self) -> bool:
        return self.popen is subprocess.Popen

    def env_for(self, phase: int, tick_paused: bool, extra: dict) -> dict:
        env = dict(self.env0)
        env.update(extra)
        env.update(
            NAOTA_PORT=str(self.port),
            NAOTA_REQUIRE_LOGIN='0',
            PYTHONUTF8='1',
            NAOTA_RESONANCE_CALL_CEILING=str(self.phase_ceiling[phase]),
        )
        if self.cli:
            env['NAOTA_CLAUDE_CLI'] = self.cli
        if tick_paused:
            env['NAOTA_RESONANCE_TICK_PAUSED'] = '1'
        return env

    def start(self, phase: int, tick_paused: bool, extra: dict, wait_s=120):
        """Spawn server/main.py for `phase` and return how many seconds it took to get healthy."""
        tick = 'nhịp dừng' if tick_paused else 'nhịp chạy'
        self.checks.require(f'dựng server giai đoạn {phase} ({tick})')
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
        log_name = f'server-{self.n}.log'
        log_file = open(os.path.join(str(self.base), log_name), 'w', encoding='utf-8')
        self.proc = self.popen(
            [sys.executable, 'server/main.py'],
            cwd=str(self.root),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0),
        )
        began = time.time()
        deadline = began + wait_s
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f'server thoát sớm, xem {log_name}')
            if self.health():
                return round(time.time() - began, 1)
            time.sleep(1)
        raise RuntimeError('server không lên kịp')

    def kill(self):
        process = self.proc
        if process is None:
            return
        # A real Windows server has children of its own: taskkill /T takes down the whole tree.
        if os.name == 'nt' and self._real_process() and hasattr(process, 'pid'):
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True)
        else:
            process.kill()
        process.wait(timeout=30)
        self.proc = None
        if self._real_process():
            time.sleep(2)


def _turn_status(reply) -> tuple:
    """(status, engine_status, turn_status, done frame) for one chat reply tuple."""
    frame_types = reply[1] or []
    done = (reply[4] if len(reply) > 4 else None) or {}
    engine_state = done.get('engine_status')
    turn_state = done.get('turn_status')
    if not frame_types or frame_types[-1] != 'turn_done':
        status = 'incomplete'
    elif engine_state != 'ok':
        status = f'engine_{engine_state or "missing"}'
    elif turn_state != 'completed':
        status = f'turn_{turn_state or "missing"}'
    else:
        status = 'done'
    return status, engine_state, turn_state, done


def chat_turn(checks, ledger, label, send):
    """Send one chat message: cost gate, then a ledger slot, then the send.

    An error or timeout still uses the slot and is never retried; an unclear outcome shuts the
    gate rather than sending again.
    """
    checks.require(f'gửi tin chat {label}')
    if not ledger.reserve(label):
        raise GateClosed(
            f'{label}: hết lượt chat đã duyệt ({ledger.used()}/{ledger.limit}), không gửi'
        )
    try:
        reply = send()
    except Exception as err:  # noqa: BLE001
        failure = type(err).__name__
        ledger.settle(label, f'error:{failure}')
        raise GateClosed(f'{label}: lượt chat lỗi ({failure}); đã tính vào hạn mức, không thử lại')
    status, engine_state, turn_state, done = _turn_status(reply)
    ledger.settle(label, status)
    if status == 'done':
        return reply, status
    checks.check(
        f'{label} engine chạy thành công và lượt hoàn tất (engine_status={engine_state!r}, '
        f'turn_status={turn_state!r}, {done.get("engine_error")!r}); '
        'turn_done một mình không chứng minh bộ não đã chạy',
        False,
    )
    refused = GateClosed(
        f'{label}: lượt chat kết thúc mà engine không chạy thành công ({status}); lỗi kỹ thuật, '
        'không đánh giá định tuyến, không gửi lại'
    )
    refused.result = reply
    raise refused


def accept(checks, http, goal_id, view, criterion, tag='pilot3'):
    """Press "accept" for one criterion through the API, as the user would."""
    criterion_id = criterion.get('id')
    checks.require(f'bấm Đạt yêu cầu cho {criterion_id}')
    feedback = {
        'kind': 'outcome_accepted',
        'expected_revision': view['revision'],
        'criterion_id': criterion['id'],
        'artifact_ref': view.get('artifact_ref'),
        'idempotency_key': f'{tag}-accept-{goal_id}-{criterion["id"]}',
    }
    return http('POST', f'/goals/{goal_id}/feedback', json=feedback)


def _payload_of(raw) -> dict:
    try:
        return json.loads(raw or '{}')
    except Exception:  # noqa: BLE001
        return {}


def outbox_rows(raw_rows) -> list:
    """Outbox rows (id, goal_id, kind, payload json, delivered_at) as plain dicts."""
    return [
        {
            'id': int(row[0]),
            'goal_id': row[1],
            'kind': row[2],
            'revision': _payload_of(row[3]).get('revision'),
            'delivered': row[4] is not None,
        }
        for row in raw_rows
    ]


def stage_notice(rows, session_reports, goal_id, kind, revision) -> tuple:
    """The notice of exactly this stage has to reach exactly this session. A notice for an older
    revision, or one that landed in another session, does not count."""
    relevant = [
        row
        for row in rows
        if (row['goal_id'], row['kind'], row['revision']) == (goal_id, kind, revision)
    ]
    if not relevant:
        return False, f'không có tin {kind} nào cho revision {revision}'
    for row in relevant:
        if not row['delivered']:
            return False, f'tin outbox:{row["id"]} chưa giao'
        report_key = f'outbox:{row["id"]}'
        in_session = [
            entry
            for entry in session_reports
            if entry.get('report') == report_key and entry.get('goal_id') == goal_id
        ]
        if not in_session:
            return False, f'tin {report_key} không có trong phiên người giao việc'
        if any(not entry.get('receipt') for entry in in_session):
            return False, f'tin {report_key} trong phiên không có biên nhận của host'
    return True, f'{len(relevant)} tin {kind} của revision {revision} có trong phiên, có biên nhận'


def _identity(path) -> str:
    return os.path.normcase(str(path.resolve()))


def preserve_work_outputs(store, principal, goal_id, deliv, out_path, preserve):
    """Copy every background output of a goal word for word, for a later human review.

    Returns (report, ok). ok is False when a copy failed or a succeeded action has no output file,
    which tells the runner to KEEP the sandbox.
    """
    from pathlib import Path

    goal = store.get(principal, goal_id)
    has_root = goal is not None and getattr(goal, 'output_root', '')
    output_dir = Path(goal.output_root) if has_root else None
    published = store.published(principal, goal_id, deliv) or {}
    publish_events = [
        {'kind': item.get('kind'), 'revision': item.get('revision'), 'payload': item.get('payload')}
        for item in store.events(principal, goal_id)
        if str(item.get('kind') or '').startswith(('publish', 'artifact_'))
    ]
    entries = []
    copied = set()
    all_good = True

    def keep_copy(source, label, entry):
        nonlocal all_good
        if out_path:
            entry['saved'] = preserve(source, label)
            all_good = all_good and entry['saved'].get('ok') is True
        else:
            entry['saved'] = {'ok': False, 'why': 'thiếu nơi lưu báo cáo'}
            all_good = False

    work_actions = [item for item in store.actions(principal, goal_id) if item['kind'] == 'work']
    for action in work_actions:
        receipt = action.get('receipt') or {}
        places = [Path(receipt['output_ref'])] if receipt.get('output_ref') else []
        if output_dir is not None:
            places.append(output_dir / f'{action["id"]}.md')
        output_file = next((place for place in places if place.is_file()), None)
        verified = action['status'] == 'succeeded' and bool(receipt.get('output_ref'))
        same_as_published = published.get('sha256') == receipt.get('output_sha256')
        entry = {
            'action': action['id'],
            'revision': action['revision'],
            'status': action['status'],
            'verified': verified,
            'receipt_output_sha256': receipt.get('output_sha256'),
            'published': bool(published) and same_as_published,
        }
        if output_file is not None:
            copied.add(_identity(output_file))
            label = f'work-r{action["revision"]}-{action["id"][-8:]}'
            keep_copy(output_file, label if verified else label + '-unverified', entry)
        elif action['status'] == 'succeeded':
            entry['saved'] = {'ok': False, 'why': 'action succeeded mà không thấy file đầu ra'}
            all_good = False
        entries.append(entry)
    if output_dir is not None and output_dir.is_dir():
        # Markdown files no action claims: keep them too, flagged as orphans.
        for stray in sorted(output_dir.glob('*.md')):
            if _identity(stray) in copied:
                continue
            entry = {'action': None, 'file': stray.name, 'status': 'orphan', 'verified': False}
            keep_copy(stray, f'work-orphan-{stray.stem[-8:]}-unverified', entry)
            entries.append(entry)
    report = {
        'items': entries,
        'publish_events': publish_events,
        'published_sha256': published.get('sha256'),
    }
    return report, all_good


def work_receipt_ok(receipt, expected: dict) -> tuple:
    """Receipt contract of one background work turn. A missing field never passes."""
    data = receipt or {}
    engine = data.get('engine') or {}
    approved = expected or {}
    provider = str(approved.get('provider') or '')
    model = str(approved.get('model') or '')
    if data.get('status') != 'succeeded':
        return False, f'status {data.get("status")!r}'
    if not provider or not model:
        return False, 'thiếu engine đã duyệt để đối chiếu'
    for field, wanted in (('provider', provider), ('model', model)):
        used, asked = engine.get(field), engine.get(f'requested_{field}')
        if not (used == asked == wanted):
            return False, f'{field} {used!r}/{asked!r}, duyệt {wanted!r}'
    observed = data.get('tool_calls_observed')
    if not isinstance(observed, int) or observed != 0:
        return False, f'tool_calls_observed {observed!r}'
    return True, 'đúng engine đã duyệt, không gọi công cụ'


def adoption_contract(acts, ceiling_left, expected: dict) -> tuple:
    """For a stage with a chat adoption note: separates a pointless redo from real progress."""
    if not acts:
        return True, 'bản tiếp nhận đủ phần khách quan: không có lượt việc nền viết lại'
    reasons = [str((act.get('intent') or {}).get('last_verdict') or '') for act in acts]
    receipts = [work_receipt_ok(act.get('receipt'), expected) for act in acts]
    within_budget = len(acts) <= int(ceiling_left)
    ok = (
        within_budget
        and all(reason == 'not_met' for reason in reasons)
        and all(passed for passed, _ in receipts)
    )
    detail = (
        f'bản tiếp nhận chưa đạt: việc nền sửa vì not_met ({len(acts)}/{ceiling_left} lượt, '
        f'lý do {reasons}), receipt: {[note for _, note in receipts]}'
    )
    return ok, detail
