"""Naota Core hands a goal to an existing team, then reports the outcome back where it was asked.

How it flows: the owner tells Core a goal on any channel (web chat, Telegram, Zalo...). Core picks
a team and calls `naota_team` op=dispatch. The job enters through the same door as the Teams page,
a job message in the team chat (`TeamRunner.submit` with `as_job`), so the queue, the leader's
routing, acceptance and history all belong to the team exactly as if the owner had typed it.
There is no second scheduler and no second store.

Rules this module enforces:
* Who may dispatch: the owner's own turn (`la_chu`) or background work the owner scheduled
  (reminders, Kanban, pulse). A step running inside a team can never open a team job, so teams
  cannot loop work onto each other. The plugin's `_find_team` keeps the team inside the turn's brain.
* Approval gates stay untouched: a job that needs the owner to accept a result or approve an
  action still stops on the owner's card. Core only reports.
* Duplicates: the correlation id becomes the job message's `client_msg_id`, so sending the same id
  again returns the existing job instead of creating another.
* The report destination comes from the running turn, never from the model, so a mistyped session
  id cannot leak a team's result into another chat or brain.
* A report goes out when the job finishes, is cancelled or waits on the owner, once per state,
  through `_notify_owner`, so the inbox always keeps a copy. Finished and passed are different
  things, and the message says which one happened.
"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Optional

import localefmt

# Longest goal accepted for one dispatch, in characters.
TEXT_MAX = 8000
# How much of the team's result is quoted in the full report.
RESULT_SHOWN = 1500
# How many watched jobs one report pass looks at.
WATCH_LIMIT = 200
# Background channels the owner set up (or allowed in Auto); they dispatch on the owner's behalf.
SCHEDULED = ('reminder', 'kanban', 'pulse')
# Channels without a message id: the same goal resent inside this window counts as one dispatch.
NO_TURN_BUCKET_S = 1800

_SHORT_RESULT = 400
_MAX_STEPS = 20
_ID_UNSAFE = re.compile(r'[^A-Za-z0-9_.:-]')
_OWNER_BLOCKS = ('waiting_user', 'acceptance_review', 'approval_expired', 'rejected')


class DispatchError(Exception):
    """A dispatch was refused; the message is shown to the model as the reason."""


def _clean(value) -> str:
    return str(value or '').strip()


def _short_hash(text: str, size: int) -> str:
    return hashlib.sha1(text.encode('utf-8')).hexdigest()[:size]


def _core_meta(task: dict) -> dict:
    return (task.get('metadata') or {}).get('core') or {}


def _clip(text: str, limit: int) -> str:
    if len(text) > limit:
        return text[:limit] + '…'
    return text


def check_caller(turn: Optional[dict]) -> dict:
    """Return the turn when it may dispatch to a team; raise `DispatchError` otherwise."""
    if not turn:
        raise DispatchError(
            'không rõ ai đang giao việc (lượt không có danh tính), nên không giao việc cho nhóm. '
            'Chủ giao ở trang Nhóm trên dashboard.'
        )
    channel = turn.get('kenh')
    if channel == 'team' or turn.get('team_gate'):
        raise DispatchError(
            'một bước việc của nhóm không được mở việc ở nhóm. '
            'Chỉ chủ hay Naota Core giao việc cho nhóm.'
        )
    owner_or_scheduled = turn.get('la_chu') or channel in SCHEDULED
    if not owner_or_scheduled:
        raise DispatchError('chỉ chủ mới giao việc cho nhóm được.')
    return turn


def report_to(turn: dict) -> str:
    """Where results go, in the `owner_chat` format of background work.

    The dashboard gets `web:<session>`. Every other channel uses the turn's chat_id, which already
    carries its prefix (zalo:, slack:...) or, for background work, its own destination. An empty
    string means Naota Core plus the inbox.
    """
    if turn.get('kenh') != 'dashboard':
        chat_id = _clean(turn.get('chat_id'))
        if chat_id == 'default':
            return ''
        return chat_id
    session = _clean(turn.get('session_id') or turn.get('chat_id'))
    if not session:
        return ''
    return 'web:' + session


def correlation(
    turn: dict, team_id: str, objective: str, given: str = '', now: Optional[float] = None
) -> str:
    """Correlation id carried Core to team and back.

    An id supplied by the model is used as given (after stripping odd characters). Otherwise it is
    derived from the turn, so a retry of the same turn after a network error lands on the same id.
    """
    supplied = _ID_UNSAFE.sub('', _clean(given))[:80]
    if supplied:
        return supplied
    goal_hash = _short_hash(f'{team_id}\n{_clean(objective)}', 10)
    session_id, message_id = turn.get('session_id'), turn.get('message_id')
    if session_id and message_id:
        return 'c-{}-{}-{}'.format(_clean(session_id)[-16:], int(message_id), goal_hash)
    job = turn.get('job')
    if job:
        return 'c-{}-{}'.format(_ID_UNSAFE.sub('', _clean(job))[-48:], goal_hash)
    moment = time.time() if now is None else now
    window = int(moment // NO_TURN_BUCKET_S)
    chat_hash = _short_hash(_clean(turn.get('chat_id')), 8)
    return 'c-{}-{}-{}'.format(chat_hash, window, goal_hash)


def _validate_goal(objective: str) -> None:
    if not objective:
        raise DispatchError('thiếu objective (việc cần nhóm làm).')
    if len(objective) > TEXT_MAX:
        raise DispatchError(
            f'objective dài quá {TEXT_MAX} ký tự; tóm lại, phần chi tiết để trong file của brain.'
        )


def _pick_mentions(ops, team: dict, assignee: str) -> list:
    """Who receives the job: the named member, or nobody named (the leader takes it)."""
    team_name = team['name']
    if not _clean(assignee):
        if not team.get('leader_key'):
            raise DispatchError(
                f"nhóm '{team_name}' chưa có trưởng nhóm để nhận việc. Truyền assignee (slug một "
                'thành viên), hoặc đặt trưởng nhóm trước (op=set_leader).'
            )
        return []
    member = ops.member_key(team, assignee)
    if ops.api.teams().is_active_member(team['team_id'], member):
        return [member]
    raise DispatchError(
        f"'{assignee}' không còn trong nhóm '{team_name}'. Dùng op=get để xem thành viên."
    )


def _quality_on(runner, team_id: str) -> bool:
    if not runner.quality:
        return False
    return bool(runner.quality.policy(team_id).get('enabled'))


def dispatch(
    ops, root: str, team: dict, objective: str, turn: dict, assignee: str = '', request_id: str = ''
) -> dict:
    """Hand ONE job to `team`, checking everything before anything is created.

    Returns task_id, correlation_id, created, task, report_to, quality and paused.
    """
    goal = _clean(objective)
    _validate_goal(goal)
    if team['status'] == 'archived':
        raise DispatchError(
            f"nhóm '{team['name']}' đã lưu trữ. Chỉ khi chủ muốn thì mở lại (op=unarchive) rồi giao."
        )
    mentions = _pick_mentions(ops, team, assignee)
    team_id = team['team_id']
    corr_id = correlation(turn, team_id, goal, request_id)
    destination = report_to(turn)
    runner = ops.api.runner()
    submitted = runner.submit(
        team_id,
        goal,
        mentions=mentions,
        as_job=True,
        client_msg_id='core:' + corr_id,
        via={'correlation_id': corr_id, 'kenh': turn.get('kenh')},
    )
    task_id = submitted.get('task_id')
    if not task_id:
        raise DispatchError('nhóm không nhận việc (không tạo được việc).')
    store = ops.deps.task_store()
    marker = {
        'correlation_id': corr_id,
        'report_to': destination,
        'kenh': _clean(turn.get('kenh')),
        'brain': root,
        'at': time.time(),
    }
    store.team_core_mark(task_id, marker)
    created = bool(submitted.get('created'))
    if created:
        ops.api.kick()
    task = store.get_task(task_id) or {}
    return {
        'task_id': task_id,
        'correlation_id': corr_id,
        'created': created,
        'task': task,
        'report_to': _core_meta(task).get('report_to', destination),
        'quality': _quality_on(runner, team_id),
        'paused': team['status'] != 'active',
    }


def find(ops, team: dict, ref: str) -> dict:
    """Look up a team job by job id (t_...) or by correlation id."""
    wanted = _clean(ref)
    if not wanted:
        raise DispatchError('thiếu task (mã việc t_... hay mã đối chiếu).')
    store = ops.deps.task_store()
    task = store.get_task(wanted) or store.team_core_find(team['team_id'], wanted)
    belongs = bool(task) and task.get('lane') == 'team' and task.get('team_id') == team['team_id']
    if belongs:
        return task
    raise DispatchError(f"không có việc '{wanted}' trong nhóm '{team['name']}'.")


# Job state and the report text


def verdict(acc: Optional[dict]) -> str:
    """Acceptance outcome: 'pass' (truly passed), 'pending' (has a contract, not passed yet), 'none'."""
    if not acc:
        return 'none'
    if acc.get('completion_valid'):
        return 'pass'
    return 'pending'


def _done_phase(acc: Optional[dict]) -> tuple:
    outcome = verdict(acc)
    if outcome == 'pass':
        code = 'done_pass'
        text = localefmt.chu('XONG và ĐẠT nghiệm thu.', 'DONE and PASSED acceptance.')
    elif outcome == 'pending':
        code = 'done_unverified'
        text = localefmt.chu(
            'Nhóm báo xong, nhưng nghiệm thu CHƯA xác nhận đạt.',
            'The team reports done, but acceptance has NOT confirmed a pass.',
        )
    else:
        code = 'done'
        text = localefmt.chu(
            'Nhóm báo xong (nhóm này không bật nghiệm thu, nên chưa có ai xác nhận đạt).',
            'The team reports done (this team has no acceptance check, so nobody confirmed a pass).',
        )
    return code, text, True, True


def _blocked_phase(kind: str, reason: str) -> tuple:
    why = reason or '-'
    if kind == 'auto_retry':
        # Temporary failure the team retries by itself: nothing to tell Core yet.
        text = localefmt.chu(
            'Gặp lỗi tạm thời, nhóm sẽ tự chạy lại: {r}',
            'Hit a temporary error, the team will retry on its own: {r}',
            r=why,
        )
        return 'retrying', text, False, False
    if kind == 'acceptance_checking':
        text = localefmt.chu('Đang kiểm nghiệm thu.', 'Acceptance check running.')
        return 'checking', text, False, False
    if kind == 'acceptance_failed':
        text = localefmt.chu(
            'Nghiệm thu KHÔNG đạt, việc dừng: {r}',
            'Acceptance FAILED, the job stopped: {r}',
            r=why,
        )
        return 'acceptance_failed', text, True, False
    if kind in _OWNER_BLOCKS or 'approval' in kind:
        text = localefmt.chu(
            'Đang chờ chủ quyết trên thẻ việc ở trang Nhóm (Naota không tự duyệt thay): {r}',
            'Waiting for the owner on the job card in Teams (Naota never approves for you): {r}',
            r=reason or kind,
        )
        return 'needs_owner', text, True, False
    text = localefmt.chu(
        'Việc bị chặn ({k}): {r}',
        'The job is blocked ({k}): {r}',
        k=kind or '-',
        r=why,
    )
    return 'blocked', text, True, False


def phase(task: dict, acc: Optional[dict], team: Optional[dict] = None) -> tuple:
    """Describe a job as (state code, sentence for people, worth reporting, finished)."""
    status = _clean(task.get('status'))
    if status == 'done':
        return _done_phase(acc)
    reason = _clean(task.get('block_reason'))[:300]
    if status == 'cancelled':
        text = localefmt.chu('Đã huỷ: {r}', 'Cancelled: {r}', r=reason or '-')
        return 'cancelled', text, True, True
    if status == 'team_blocked':
        return _blocked_phase(_clean(task.get('block_kind')), reason)
    if status == 'team_running':
        text = localefmt.chu('Nhóm đang làm.', 'The team is working on it.')
        return 'running', text, False, False
    if team and team.get('status') == 'paused':
        text = localefmt.chu('Đang nằm chờ: nhóm đang tạm dừng.', 'Waiting: the team is paused.')
    else:
        text = localefmt.chu('Đang chờ tới lượt.', 'Waiting for its turn.')
    return 'queued', text, False, False


def _step_rows(ops, task_id) -> list:
    """Up to 20 steps of the job; a broken step list must not hide the job itself."""
    try:
        raw_steps = ops.api.teams().steps(task_id)
        rows = []
        for step in raw_steps:
            rows.append(
                {
                    'agent_key': step.get('agent_key') or '',
                    'kind': step.get('kind') or '',
                    'status': step.get('status') or '',
                }
            )
    except Exception:  # noqa: BLE001
        return []
    return rows[:_MAX_STEPS]


def view(ops, team: dict, task: dict) -> dict:
    task_id = task['id']
    acc = ops.api.runner().acceptance_view(team, task_id)
    state_code, sentence = phase(task, acc, team)[:2]
    return {
        'task_id': task_id,
        'title': task.get('title') or '',
        'status': task.get('status') or '',
        'block_kind': task.get('block_kind') or '',
        'phase': state_code,
        'line': sentence,
        'verdict': verdict(acc),
        'acceptance_status': (acc or {}).get('status') or '',
        'correlation_id': _core_meta(task).get('correlation_id') or '',
        'result': _clean(task.get('result')),
        'steps': _step_rows(ops, task_id),
        'team': team['name'],
    }


def report_text(team: dict, task: dict, line: str) -> tuple:
    """Two versions of a report: full (web chat and inbox) and short (Telegram, Zalo)."""
    team_name = team['name']
    heading = localefmt.chu(
        'Nhóm {n} báo về việc "{t}" (mã {i}):',
        'Team {n} on the job "{t}" ({i}):',
        n=team_name,
        t=task.get('title') or '',
        i=task['id'],
    )
    footer = localefmt.chu(
        'Xem đủ ở trang Nhóm, nhóm {n}, tab Việc. Mã đối chiếu: {c}.',
        'Full detail on the Teams page, team {n}, Jobs tab. Correlation id: {c}.',
        n=team_name,
        c=_core_meta(task).get('correlation_id') or '',
    )
    result = _clean(task.get('result'))
    quote_result = bool(result) and task.get('status') == 'done'
    full_parts = [heading, line]
    short_parts = [heading, line]
    if quote_result:
        full_parts += ['', _clip(result, RESULT_SHOWN)]
        short_parts.append(_clip(result, _SHORT_RESULT))
    full_parts += ['', footer]
    return '\n'.join(full_parts), '\n'.join(short_parts)


def due_reports(api) -> list:
    """Reports owed to Core right now: one per reportable state not yet reported, per Core job.

    Runs on the team loop's worker thread.
    """
    store = api.deps.task_store()
    pending = []
    for task in store.team_core_watch(WATCH_LIMIT):
        task_id = task['id']
        team = api.teams().get(task.get('team_id') or '')
        if not team:
            store.team_core_said(task_id, 'team_gone', closed=True)
            continue
        acc = api.runner().acceptance_view(team, task_id)
        state_code, sentence, worth_reporting, finished = phase(task, acc, team)
        state_key = '{}:{}:{}'.format(
            state_code, task.get('block_kind') or '', task.get('team_rev') or 0
        )
        already_said = (task.get('metadata') or {}).get('core_said') == state_key
        if not worth_reporting or already_said:
            continue
        core = _core_meta(task)
        full, short = report_text(team, task, sentence)
        pending.append(
            {
                'task_id': task_id,
                'key': state_key,
                'closed': finished,
                'report_to': core.get('report_to') or '',
                'brain': core.get('brain') or team.get('brain_id') or '',
                'text': full,
                'short': short,
                'dedup': f'teamcore:{task_id}:{state_key}',
            }
        )
    return pending
