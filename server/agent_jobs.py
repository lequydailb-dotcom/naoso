"""The Jobs tab of one assistant on the Team page.

Everything one assistant works on (identified by its lasting `agent_key`, inside a single brain) is
read straight from the stores that own it; nothing is copied into a store of its own. Five sources:

- team: jobs of the `team` lane in kanban.sqlite3 plus their steps in team.sqlite3. The assistant
  shows up when it is the assignee, the coordinator, or only ran a sub-step (help, synthesis), so a
  member who did a small part still sees the job.
- chat: ordinary Kanban jobs queued from the private chat with the assistant (a web session of the
  `agent:<slug>` channel pinned to this key) and jobs given with the Assign button of this tab (their
  idempotency key is `agent:<key>:<slug>:...:<nonce>`).
- auto: the Resonance goals of the assistant, older goals it reviews, and (owner, 16/11/2026) every
  run it started on its own. Those runs come from the same ledger rows that the "ran N times today"
  figure counts (`agent_budget.runs`), so the figure and the tab always agree.
- workflow: workflow runs in which the assistant did at least one step. Steps carry
  `agent_slug`/`agent_key`; older runs only have a display name and are left out, since a name cannot
  safely tell two assistants apart.
- schedule: reminders and loops that run as the assistant (their `agent` field). Before this, a
  recurring job of an assistant only appeared on the Tasks page.

Each job lands in exactly one bucket: `running`, `waiting`, `needs_you` or `done`. Progress is the
real step count of a team job, never an invented percentage. The assistant's part in a job is one of
`coordinator`, `worker`, `helper`, `verifier`, plus `verifier_legacy` for an old goal it reviews.

Every card carries `next`, the following step worked out here (a code plus arguments that the page
puts into words): its place in the team queue, waiting for the assistant to finish elsewhere, waiting
on the owner and why, switch AI self-running on, press Resume.

Lists filter by `source` and `bucket` and page with `cursor` (an offset) and `limit`. Finished jobs
are read through a window just wide enough for the page being shown, so no fixed cap hides old work.

`assign` makes ONE Kanban job tagged with the assistant (or a team job for it, through the team
engine). A verification job records `v` and the checked item in its idempotency key, which lives as
long as the job. Reading never creates anything, and plain chat never spawns jobs.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from typing import Any, Optional

# Mirrors of resonance.ENGINE_BLOCKS and of GoalStore.STUCK_REASONS / STUCK_CLOSE_S. Copied rather
# than imported so this module stays free of the goal store; test_agent_jobs_stuck.py checks that
# the copies still match.
ENGINE_BLOCKS = ('engine_blocked', 'engine_build')
STUCK_REASONS = ('engine_blocked', 'engine_build', 'budget', 'budget_maker', 'budget_reviewer')
STUCK_CLOSE_DAYS = 3

BUCKETS = ('running', 'waiting', 'needs_you', 'done')
SOURCES = ('team', 'chat', 'auto', 'workflow', 'schedule')
ROLES = ('coordinator', 'worker', 'helper', 'verifier', 'verifier_legacy')
RESULT_CHARS = 280
PAGE = 30
MAX_PAGE = 100
# Smallest history read per source; the real window is offset + page size + 1 (see `collect`).
TEAM_HISTORY = 30
GOAL_LIMIT = 40
# A job finished less than this many seconds ago lights the green dot on the avatar. Only the few
# newest finished jobs of each source are read for that.
DONE_FRESH = 24 * 3600
FRESH_WINDOW = 3
# Same cap the Kanban store uses for list_tasks. Old finished jobs leave the board on their own, so
# the set of live jobs stays small.
KANBAN_LIMIT = 5000
# A workflow run still marked running six hours after it began was cut off (the server stopped in
# the middle and nothing closed it). It goes under Needs you instead of looking busy for ever; no
# real workflow step takes that long.
STALE_RUN = 6 * 3600

# Store status -> bucket, for each kind of record.
_TEAM_BUCKET = {
    'team_running': 'running',
    'team_queued': 'waiting',
    'team_blocked': 'needs_you',
    'done': 'done',
    'cancelled': 'done',
}
_KANBAN_BUCKET = {
    'running': 'running',
    'triage': 'waiting',
    'todo': 'waiting',
    'ready': 'waiting',
    'review': 'needs_you',
    'blocked': 'needs_you',
    'done': 'done',
    'cancelled': 'done',
}
_RUN_BUCKET = {'running': 'running', 'waiting': 'needs_you', 'done': 'done', 'error': 'done'}
# Display order of the buckets: what needs the owner comes first, history last.
_ORDER = {name: rank for rank, name in enumerate(('needs_you', 'running', 'waiting', 'done'))}
_TEAM_LIVE = ('team_queued', 'team_running', 'team_blocked')


def _excerpt(text: Any, n: int = RESULT_CHARS) -> str:
    """One line of at most `n` characters. str.split() folds the same whitespace as the regex
    `\\s+` would, many times faster; on a full page of jobs the regex used to dominate."""
    flat = ' '.join(str(text or '').split())
    if len(flat) <= n:
        return flat
    return flat[: n - 1].rstrip() + '…'


def _card(job_id: str, source: str, *, bucket: str, status: str, title: str = '', **extra) -> dict:
    """The fields every card has, with the usual empty values; `extra` adds or overrides."""
    card = {
        'id': job_id,
        'source': source,
        'source_id': '',
        'source_label': '',
        'title': title,
        'status': status,
        'bucket': bucket,
        'roles': [],
        'kind': 'task',
        'link_token': '',
        'progress': None,
        'my_steps': [],
        'result': '',
        'reason': '',
        'next': None,
        'queue_pos': None,
        'cancelled': False,
        'updated_at': 0.0,
        'open': None,
        'cancel': None,
        'priority': None,
    }
    card.update(extra)
    return card


# ----- the job text: request, done criteria, verification -----
# These lines are read by the MODEL, so they are not translated with the interface. The durable job
# type lives in the idempotency key; the lines let the model see it and let a team job (which has
# no key of ours) be read back.
VERIFY_LINE = 'Loại việc: Kiểm chứng'
LINK_PREFIX = 'Kiểm chứng cho:'
CRITERIA_PREFIX = 'Tiêu chí xong:'
_ITEM_KINDS = 'goal|team|kanban'
_LINK_RE = re.compile(
    '^' + re.escape(LINK_PREFIX) + r' .*\(((?:' + _ITEM_KINDS + r'):[A-Za-z0-9_-]+)\)\s*$',
    re.M,
)
_LINK_TOKEN_RE = re.compile('^(' + _ITEM_KINDS + r'):([A-Za-z0-9_-]{1,64})$')
_VERIFY_LINE_RE = re.compile('^' + re.escape(VERIFY_LINE) + r'\s*$', re.M)


def brief(text: str, criteria: str = '', kind: str = 'task', link: Optional[dict] = None) -> str:
    """Job text: the request first (a team job takes its title from the top), then a block with the
    job type, the item being checked and the done criteria."""
    footer = []
    if kind == 'verify':
        footer.append(VERIFY_LINE)
        if link and link.get('id'):
            label = ' '.join(str(link.get('title') or '').split())[:140] or link['id']
            footer.append(f'{LINK_PREFIX} {label} ({link["id"]})')
    wanted = str(criteria or '').strip()
    if wanted:
        footer.append(CRITERIA_PREFIX + '\n' + wanted)
    blocks = [str(text or '').strip()]
    if footer:
        blocks.append('\n'.join(footer))
    return '\n\n'.join(blocks)


def parse_brief(text: Any) -> dict:
    """Read {kind, link} back out of a job text (used for team jobs)."""
    body = str(text or '')
    found = _LINK_RE.search(body)
    return {
        'kind': 'verify' if _VERIFY_LINE_RE.search(body) else 'task',
        'link': found.group(1) if found else '',
    }


def clean_link(token: Any) -> str:
    """A valid checked-item token (`goal:<id>`, `team:<id>`, `kanban:<id>`), or ''."""
    candidate = str(token or '').strip()
    return candidate if _LINK_TOKEN_RE.match(candidate) else ''


def _web_session(task: dict) -> str:
    """The dashboard chat session a Kanban job reports to, or ''."""
    chat_id = str(task.get('chat_id') or '')
    return chat_id[len('web:') :] if chat_id.startswith('web:') else ''


def _goal_link(token: str, goal_id: str, goals, principal) -> Optional[dict]:
    goal = goals.get(principal, goal_id)
    if goal is None:
        return None
    try:
        owner = goals.goal_agent_key(principal, goal_id) or ''
    except Exception:  # noqa: BLE001
        owner = ''
    headline = getattr(goal, 'understanding', '') or getattr(goal, 'request_ref', '') or goal_id
    session = getattr(goal, 'session_id', '') or ''
    return {
        'id': token,
        'title': _excerpt(headline, 140),
        'owner_key': owner,
        'open': {'kind': 'chat', 'session_id': session, 'goal_id': goal_id},
    }


def _task_link(token: str, kind: str, task_id: str, root: str, tasks) -> Optional[dict]:
    task = tasks.get_task(task_id)
    if not task or str(task.get('brain_root') or '') != str(root):
        return None
    is_team = task.get('lane') == 'team'
    if is_team != (kind == 'team'):
        return None
    title = task.get('title') or ''
    if is_team:
        return {
            'id': token,
            'title': title,
            'owner_key': task.get('assignee_key') or '',
            'open': {'kind': 'team', 'team_id': task.get('team_id') or '', 'task_id': task_id},
        }
    session = _web_session(task)
    if session:
        target = {'kind': 'chat', 'session_id': session}
    else:
        target = {'kind': 'work', 'task_id': task_id}
    return {'id': token, 'title': title, 'owner_key': assigned_key(task) or '', 'open': target}


def resolve_link(
    token: str, root: str, *, tasks=None, goals=None, principal=None
) -> Optional[dict]:
    """{id, title, owner_key, open} of the checked item, looked up in this brain only. None when it
    is gone or lives in another brain."""
    parsed = _LINK_TOKEN_RE.match(str(token or ''))
    if not parsed:
        return None
    kind, item_id = parsed.group(1), parsed.group(2)
    try:
        if kind == 'goal':
            return _goal_link(token, item_id, goals, principal) if goals is not None else None
        return _task_link(token, kind, item_id, root, tasks) if tasks is not None else None
    except Exception:  # noqa: BLE001
        return None


# ----- team source -----


def _blocked_on(agent_key: str, task: dict, steps: list) -> bool:
    """Does a blocked team job wait on this member? A step that waits for the owner's approval
    (`waiting_owner`) names its member. A block of the whole job (a question, the acceptance check, a
    cap) belongs to the assignee, failing that to the coordinator. With neither, every member counts."""
    waiting_members = {
        step.get('agent_key') for step in steps if step.get('status') == 'waiting_owner'
    }
    if waiting_members:
        return agent_key in waiting_members
    responsible = task.get('assignee_key') or task.get('coordinator_key')
    return not responsible or responsible == agent_key


def _queue_jobs(queue: dict) -> list:
    """Open jobs of a team queue in display order: running, waiting, blocked."""
    return [
        *(queue.get('running') or []),
        *(queue.get('waiting') or []),
        *(queue.get('blocked') or []),
    ]


def _steps_by_job(teams, job_ids: list) -> dict:
    """Steps of many jobs in one read when the store offers it, otherwise one read per job."""
    bulk = getattr(teams, 'steps_of', None)
    if callable(bulk):
        return bulk(job_ids)
    return {job_id: teams.steps(job_id) for job_id in job_ids}


def _team_rows(team_ids: list, teams, tasks, window: int, memo: Optional[dict]) -> dict:
    """{team_id: (queue, jobs to show, more finished jobs exist, {job id: steps})}.

    `memo` lives for one request that asks about several assistants, so a team is read once and not
    once per member: a team's queue is the same whoever asks (12 assistants over 300 teams used to
    take 6 s). Steps for every job of every team come from a single read of the team store; reading
    per team opened that store once per team."""
    result = {}
    pending = []
    for team_id in team_ids:
        cached = memo.get((team_id, window)) if memo is not None else None
        if cached is not None:
            result[team_id] = cached
            continue
        queue = tasks.team_queue(team_id)
        history, more = [], False
        if window > 0:
            history = list(tasks.team_history(team_id, window + 1))
            if len(history) > window or len(history) >= 500:
                history, more = history[:window], True
        pending.append((team_id, queue, _queue_jobs(queue) + history, more))
    job_ids = [job['id'] for _team, _queue, jobs, _more in pending for job in jobs]
    steps = _steps_by_job(teams, job_ids) if job_ids else {}
    for team_id, queue, jobs, more in pending:
        entry = (queue, jobs, more, {job['id']: steps.get(job['id']) or [] for job in jobs})
        result[team_id] = entry
        if memo is not None:
            memo[(team_id, window)] = entry
    return result


def team_live(agents: dict, root: str, teams, tasks, since: float) -> Optional[dict]:
    """Bulk read of what `_team_jobs` needs to count the open work of every assistant of a brain:
    {"teams": {agent_key: its teams}, "rows": {team_id: (queue, jobs, steps of those jobs)}}.

    "rows" only has teams with an open job or one finished since `since`; other teams add nothing
    to a count that ignores older finished jobs (collect with history=False and done_since). Returns
    None when the stores cannot answer in bulk. Reading team by team made the badges on the
    assistant cards slower with every team ever created."""
    bulk_rows = getattr(tasks, 'team_live_rows', None)
    if teams is None or not callable(bulk_rows):
        return None
    keys = list(dict.fromkeys(key for key in agents.values() if key))
    bulk_teams = getattr(teams, 'teams_of_agents', None)
    if callable(bulk_teams):
        team_lists = bulk_teams(keys)
    else:
        team_lists = {key: teams.teams_of_agent(key) for key in keys}
    in_brain = {
        key: [team for team in team_lists.get(key) or [] if team.get('brain_id') == root]
        for key in keys
    }
    team_ids = [team['team_id'] for listed in in_brain.values() for team in listed]
    read = bulk_rows(team_ids, since, FRESH_WINDOW)
    jobs_by_team = {
        team_id: (got['queue'], _queue_jobs(got['queue']) + list(got['history']))
        for team_id, got in read.items()
    }
    steps = _steps_by_job(teams, [job['id'] for _q, jobs in jobs_by_team.values() for job in jobs])
    rows = {
        team_id: (queue, jobs, {job['id']: steps.get(job['id']) or [] for job in jobs})
        for team_id, (queue, jobs) in jobs_by_team.items()
    }
    return {'teams': in_brain, 'rows': rows}


def _team_roles(agent_key: str, task: dict, my_steps: list, kind: str) -> list:
    roles = []
    step_kinds = [step['kind'] for step in my_steps]
    if (
        task.get('coordinator_key') == agent_key
        or 'plan' in step_kinds
        or 'synthesize' in step_kinds
    ):
        roles.append('coordinator')
    if task.get('assignee_key') == agent_key or 'work' in step_kinds:
        roles.append('verifier' if kind == 'verify' else 'worker')
    if 'help' in step_kinds:
        roles.append('helper')
    return roles


def _team_jobs(
    agent_key: str,
    root: str,
    teams,
    tasks,
    window: int = TEAM_HISTORY,
    flags: Optional[dict] = None,
    memo: Optional[dict] = None,
    ahead: Optional[dict] = None,
) -> list:
    if teams is None:
        return []
    try:
        busy = teams.busy_of(agent_key)
    except Exception:  # noqa: BLE001
        busy = None
    busy_team = ((teams.get(busy.get('team_id')) or {}).get('name') or '') if busy else ''
    known = ahead['teams'].get(agent_key) if ahead is not None else None
    if known is None:
        known = teams.teams_of_agent(agent_key)
    my_teams = [team for team in known if team.get('brain_id') == root]
    loaded = {}
    if ahead is None:
        loaded = _team_rows([team['team_id'] for team in my_teams], teams, tasks, window, memo)
    cards = []
    for team in my_teams:
        team_id = team['team_id']
        if ahead is not None:
            if team_id not in ahead['rows']:
                continue  # nothing open and nothing just finished: this team adds no job
            queue, jobs, steps_by = ahead['rows'][team_id]
            more = False
        else:
            queue, jobs, more, steps_by = loaded[team_id]
        if more and flags is not None:
            flags['done_more'] = True
        place = {job['id']: rank for rank, job in enumerate(queue.get('waiting') or [], start=1)}
        context = (team_id, team.get('name') or '', queue, place, busy, busy_team)
        for task in jobs:
            card = _team_card(agent_key, task, steps_by.get(task['id']) or [], context)
            if card is not None:
                cards.append(card)
    return cards


def _team_card(agent_key: str, task: dict, steps: list, context: tuple) -> Optional[dict]:
    """The card of one team job the assistant takes part in; None when it has no part in it."""
    team_id, team_name, queue, place, busy, busy_team = context
    task_id = task['id']
    my_steps = [step for step in steps if step.get('agent_key') == agent_key]
    if task.get('assignee_key') == agent_key:
        parsed = parse_brief(task.get('intent'))
    else:
        parsed = {'kind': 'task'}
    roles = _team_roles(agent_key, task, my_steps, parsed['kind'])
    if not roles:
        return None
    status = str(task.get('status') or '')
    counted = [step for step in steps if step.get('status') != 'cancelled']
    blocked = status == 'team_blocked'
    reason = _excerpt(task.get('block_reason'), 200) if blocked else ''
    follow_up = None
    if status == 'team_queued':
        if busy and busy.get('team_id') != team_id:
            follow_up = {'code': 'busy', 'team': busy_team}
        else:
            follow_up = {'code': 'queue', 'n': place.get(task_id), 'team': team_name}
    elif blocked:
        follow_up = {'code': 'needs_you', 'reason': reason}
    bucket = _TEAM_BUCKET.get(status, 'waiting')
    if blocked and not _blocked_on(agent_key, task, counted):
        # A blocked job is one thing for the owner to settle. Only the member it waits on files it
        # under Needs you; for the others it simply waits.
        bucket = 'waiting'
    ref = {'kind': 'team', 'team_id': team_id, 'task_id': task_id}
    priority = None
    if status in ('team_queued', 'team_blocked'):
        # Moves the job inside the team queue through the team's own route, guarded by the queue
        # version (compare-and-swap).
        priority = {
            **ref,
            'on': task.get('team_prio') is None,
            'version': int(queue.get('version') or 0),
        }
    finished = sum(1 for step in counted if step.get('status') == 'done')
    return _card(
        f'team:{task_id}',
        'team',
        bucket=bucket,
        status=status,
        title=task.get('title') or '',
        source_id=team_id,
        source_label=team_name,
        roles=roles,
        kind=parsed['kind'],
        link_token=parsed.get('link') or '',
        progress={'done': finished, 'total': len(counted)},
        my_steps=[{'kind': step['kind'], 'status': step['status']} for step in my_steps],
        result=_excerpt(task.get('result')) if status == 'done' else '',
        reason=reason,
        next=follow_up,
        queue_pos=place.get(task_id),
        cancelled=status == 'cancelled',
        updated_at=float(task.get('updated_at') or 0),
        open=dict(ref),
        cancel=dict(ref) if status in _TEAM_LIVE else None,
        priority=priority,
    )


# ----- private chat source -----


def _session_pins(goals, session_ids: list, *, bulk_only: bool = False) -> dict:
    """{session id: pinned agent key}, in one query when the store allows it."""
    if goals is None or not session_ids:
        return {}
    if hasattr(goals, 'session_pins'):
        return goals.session_pins(session_ids)
    if bulk_only:
        return {}
    return {sid: (goals.session_pin(sid) or {}).get('agent_key') for sid in session_ids}


def _chat_sessions(agent_key: str, slug: str, brain_keys: Any, sessions, goals) -> dict:
    """{session_id: title} of the private chats that belong to THIS key. A session pinned to another
    key (an earlier assistant with the same slug) is dropped; an unpinned one is taken on slug alone
    because no turn has stamped it yet."""
    if sessions is None or not slug:
        return {}
    listed = sessions.list_sessions(
        limit=200, brain=brain_keys, include_archived=True, channel=f'agent:{slug}'
    )
    try:
        # One read for all sessions; asking per session opened hundreds of connections.
        pins = _session_pins(goals, [row['id'] for row in listed])
    except Exception:  # noqa: BLE001
        pins = {}
    titles = {}
    for row in listed:
        pinned = pins.get(row['id'])
        if not pinned or pinned == agent_key:
            titles[row['id']] = row.get('title') or ''
    return titles


def report_session(agent_key: str, slug: str, brain_keys: Any, sessions, goals) -> Optional[str]:
    """The private chat that receives reports of jobs given with the Assign button: a session of
    this key that is NOT archived, preferring one that already has messages (an empty one is the
    session the page opens on its own when the assistant is clicked). None: the caller opens one."""
    if sessions is None or not slug:
        return None
    listed = sessions.list_sessions(limit=50, brain=brain_keys, channel=f'agent:{slug}')
    try:
        pins = _session_pins(goals, [row['id'] for row in listed], bulk_only=True)
    except Exception:  # noqa: BLE001
        pins = {}
    usable = [row for row in listed if not pins.get(row['id']) or pins.get(row['id']) == agent_key]
    for row in usable:
        if int(row.get('msg_count') or 0) > 0:
            return row['id']
    return usable[0]['id'] if usable else None


# ----- what a Needs you job asks of the owner -----
# A Needs you card once showed only "Waiting for you: <first 200 characters of the result>" with
# Open and Cancel. A question could not be told from a failed check or a result to approve, a
# question at the end of a long result was cut off, and the buttons for each case lived only on
# the Tasks page. `ask` names the case and carries what the owner needs; the tab draws the buttons.
ACCEPTANCE_FAILED = 'acceptance_failed'  # same value as task_store.ACCEPTANCE_FAILED (not imported)
NEEDS_INPUT = '[[NEEDS_INPUT]]'
_NEEDS_INPUT_LINE = re.compile(r'^[\s>#*_`\-•|]*' + re.escape(NEEDS_INPUT), re.MULTILINE)
_QUESTION_LEAD = re.compile(r'^[\s*_`:|\-]+')
_POINT_BULLET = re.compile(r'^\s*(?:[-*•]|\d+[.)])\s+')
_SENTENCE_END = re.compile(r'(?<=[.!?;])\s+')
ASK_CHARS = 600
# Length of "what the worker did" on a card and of the work a self-run reports (600 in both).
DID_CHARS = 600
ACCEPTANCE_POINTS = 3
_POINT_CHARS = 240


def acceptance_points(why: Any, limit: int = ACCEPTANCE_POINTS) -> list:
    """Up to `limit` short points from the checker's reason: its own lines or bullets, else its
    sentences. tasks.acceptance_points (the bell message) follows the same rule;
    test_agent_jobs_ask.py keeps the two equal."""
    text = str(why or '').strip()
    if not text:
        return []
    points = [_POINT_BULLET.sub('', line).strip() for line in text.splitlines()]
    points = [point for point in points if point]
    if len(points) < 2:
        whole = points[0] if points else text
        points = [part.strip() for part in _SENTENCE_END.split(whole) if part.strip()]
    trimmed = []
    for point in points[:limit]:
        if len(point) > _POINT_CHARS:
            point = point[: _POINT_CHARS - 1].rstrip() + '…'
        trimmed.append(point)
    return trimmed


def _split_needs_input(result: Any) -> tuple:
    """(work done, question) of a result that asks for a person. The question is everything from
    the LAST line starting with [[NEEDS_INPUT]]; the work is what comes before. ("", "") if the
    marker is absent."""
    text = str(result or '')
    markers = list(_NEEDS_INPUT_LINE.finditer(text))
    if not markers:
        return '', ''
    last = markers[-1]
    question = _QUESTION_LEAD.sub('', text[last.end() :]).strip()
    return text[: last.start()].strip(), question


def ask_of(task: dict) -> dict:
    """What a Kanban job under Needs you wants from the owner, as `kind`:

    - "question": the worker asked something. `via` is "answer" for a job blocked on needs_input
      (POST /kanban/task/answer) or "followup" for an older job that finished with the marker
      (POST /kanban/task/followup).
    - "check": the automatic check failed; `points` are its remarks. Keep it or send it back.
    - "review": finished and waiting for approval.
    - "permission": the job wants approval before a real outside action.
    - "stuck": blocked by something else (a plan limit, a technical problem). `text` is filled only
      for a limit, whose reason is already written for people; raw errors stay off the card.

    `did` carries the worker's output so the decision can be made from the card alone."""
    status = str(task.get('status') or '')
    block_kind = str(task.get('block_kind') or '')
    block = block_kind if status == 'blocked' else None
    meta = task.get('metadata') or {}
    result = str(task.get('result') or '')
    reason = str(task.get('block_reason') or '').strip()
    ask = {'task_id': str(task.get('id') or '')}
    if block == 'needs_input':
        history = [pair for pair in (meta.get('qa') or []) if isinstance(pair, dict)]
        pending = ''
        if history and not history[-1].get('a'):
            pending = str(history[-1].get('q') or '').strip()
        did, asked = _split_needs_input(result)
        # The stored question is a single line taken from the result (tasks._needs_input_reason),
        # while the result holds the full question from the marker on: show the longer one.
        question = asked if len(asked) > len(pending) else pending
        ask.update(
            kind='question',
            via='answer',
            text=_excerpt(question or reason, ASK_CHARS),
            did=_excerpt(did, DID_CHARS),
        )
    elif block == ACCEPTANCE_FAILED:
        ask.update(
            kind='check',
            points=acceptance_points(reason),
            did=_excerpt(result, DID_CHARS),
            retried=int(meta.get('acceptance_fixes') or 0) > 0,
        )
    elif block == 'capability':
        ask['kind'] = 'permission'
    elif status == 'review':
        ask.update(kind='review', did=_excerpt(result, DID_CHARS))
    elif status == 'done':
        did, asked = _split_needs_input(result)
        ask.update(
            kind='question',
            via='followup',
            text=_excerpt(asked or result, ASK_CHARS),
            did=_excerpt(did, DID_CHARS),
        )
    else:
        ask.update(kind='stuck', text=_excerpt(reason, ASK_CHARS) if block_kind == 'limit' else '')
    return ask


def _kanban_next(
    bucket: str, board_off: bool, assigned: bool, busy_title: Optional[str], reason: str
):
    if bucket == 'needs_you':
        return {'code': 'needs_you', 'reason': reason}
    if bucket != 'waiting':
        return None
    if board_off:
        return {'code': 'board_off'}
    if assigned and busy_title is not None:
        # Say which job it queues behind.
        return {'code': 'agent_busy', 'title': _excerpt(busy_title, 120)}
    return {'code': 'queued'}


def _kanban_jobs(
    agent_key: str,
    slug: str,
    root: str,
    brain_keys: Any,
    tasks,
    sessions,
    goals,
    history: bool = True,
    rows: Optional[list] = None,
) -> list:
    chats = _chat_sessions(agent_key, slug, brain_keys, sessions, goals)
    try:
        board_off = tasks.board_mode(root) == 'off'
    except Exception:  # noqa: BLE001
        board_off = False
    if rows is None:
        rows = tasks.list_tasks(root, include_archived=False, limit=KANBAN_LIMIT)
    # An assistant runs one directly given job at a time (task_store.next_candidate). Jobs behind a
    # running one of the same assistant say they wait for it.
    busy_title = None
    if agent_key:
        for row in rows:
            if row.get('status') == 'running' and assigned_key(row) == agent_key:
                busy_title = str(row.get('title') or '')
                break
    cards = []
    for task in rows:
        session = _web_session(task)
        info = parse_assign(task.get('idempotency_key'))
        # A job from the Assign button carries the key in its idempotency key (metadata is rewritten
        # when the job finishes); a job queued from the private chat is matched by its pinned session.
        if info is None:
            if not session or session not in chats:
                continue
        elif info['agent_key'] != agent_key:
            continue
        status = str(task.get('status') or '')
        result = task.get('result')
        bucket = _KANBAN_BUCKET.get(status, 'waiting')
        if status == 'done' and NEEDS_INPUT in str(result or ''):
            bucket = 'needs_you'
        if bucket == 'done' and not history:
            continue
        needs_you = bucket == 'needs_you'
        reason = _excerpt(task.get('block_reason') or result, 200) if needs_you else ''
        kind = info['kind'] if info is not None else 'task'
        idle_board = board_off and bucket == 'waiting'
        task_id = task['id']
        if session:
            target = {'kind': 'chat', 'session_id': session}
        else:
            target = {'kind': 'work', 'task_id': task_id}
        live = status not in ('done', 'cancelled', 'archived')
        cards.append(
            _card(
                f'kanban:{task_id}',
                'chat',
                bucket=bucket,
                status=status,
                title=task.get('title') or '',
                source_id=session,
                source_label=chats.get(session, ''),
                roles=['verifier' if kind == 'verify' else 'worker'],
                kind=kind,
                link_token=(info or {}).get('link') or '',
                result=_excerpt(result) if status in ('done', 'review') else '',
                reason=reason,
                next=_kanban_next(bucket, board_off, info is not None, busy_title, reason),
                ask=ask_of(task) if needs_you else None,
                # With AI self-running off a queued job never starts alone: offer to run it now.
                start={'task_id': task_id} if idle_board else None,
                board_off=bool(idle_board),
                cancelled=status == 'cancelled',
                updated_at=float(task.get('updated_at') or 0),
                open=target,
                cancel={'kind': 'kanban', 'task_id': task_id} if live else None,
                # Kanban has no priority route yet, so no pretend button (priority stays None).
            )
        )
    return cards


# ----- auto source: goals and self-started runs -----


def _trim_finished(
    rows: list, window: int, is_finished, flags: Optional[dict], flag: bool = True
) -> list:
    """Keep every open row and the newest `window` finished ones (rows come newest first). Sets
    flags["done_more"] when finished rows were dropped and `flag` allows it."""
    finished = [row for row in rows if is_finished(row)]
    if len(finished) <= window:
        return rows
    dropped = {row['id'] for row in finished[window:]}
    if flags is not None and flag:
        flags['done_more'] = True
    return [row for row in rows if row['id'] not in dropped]


def _auto_jobs(
    agent_key: str, goals, principal, window: int = GOAL_LIMIT, flags: Optional[dict] = None
) -> list:
    if goals is None:
        return []
    rows = goals.agent_goal_rows(principal, agent_key, max(0, window) + 1)
    rows = _trim_finished(rows, window, lambda g: str(g.get('status') or '') != 'active', flags)
    return [_goal_card(goal) for goal in rows]


def _goal_card(goal: dict) -> dict:
    status = str(goal.get('status') or '')
    run_state = str(goal.get('run_state') or '')
    legacy = goal.get('role') == 'reviewer'
    paused = bool(goal.get('paused'))
    active = status == 'active'
    if not active:
        bucket = 'done'
    elif paused or run_state == 'blocked':
        bucket = 'needs_you'
    elif run_state == 'running':
        bucket = 'running'
    else:
        bucket = 'waiting'
    needs_you = bucket == 'needs_you'
    reason = str(goal.get('block_reason') or '') if needs_you else ''
    # Stuck on the background engine: the card names the fix, opens the Models page and offers a
    # real Retry, instead of only saying the engine could not run.
    engine = needs_you and not paused and not legacy and reason in ENGINE_BLOCKS
    if active and paused and not legacy:
        follow_up = {'code': 'resume'}
    elif engine:
        follow_up = {'code': 'engine'}
    elif needs_you:
        follow_up = {'code': 'needs_you', 'reason': reason}
    else:
        follow_up = None
    revision = int(goal.get('revision') or 0)
    goal_id = goal['id']
    can_act = active and not legacy
    resume = None
    if can_act and (paused or engine):
        # Resume / Retry go through the goal's `resume` command with the revision on screen.
        resume = {
            'goal_id': goal_id,
            'revision': revision,
            'label': 'retry' if engine else 'resume',
        }
    dead_end = needs_you and not paused and reason in STUCK_REASONS
    session = goal.get('session_id') or ''
    return _card(
        f'goal:{goal_id}',
        'auto',
        bucket=bucket,
        status=status,
        title=_excerpt(goal.get('understanding') or goal.get('request_ref') or goal_id, 140),
        source_id=session,
        run_state=run_state,
        roles=['verifier_legacy' if legacy else 'worker'],
        reason=reason,
        next=follow_up,
        reason_code=str(goal.get('reason_code') or ''),
        revision=revision,
        cancelled=status == 'cancelled',
        failed=status == 'failed',
        updated_at=float(goal.get('updated_at') or 0),
        open={'kind': 'chat', 'session_id': session, 'goal_id': goal_id},
        cancel={'kind': 'goal', 'goal_id': goal_id, 'revision': revision} if can_act else None,
        resume=resume,
        fix='models' if engine else None,
        # A dead-end block closes on its own after this many days (resonance_store.close_stuck).
        auto_close_days=STUCK_CLOSE_DAYS if dead_end else None,
    )


# Runs the assistant began by itself (owner, 16/11/2026: the Auto block read "ran 1 time" while the
# tab was empty). The title code comes from the ledger row's purpose; the page puts it into words.
_RUN_TITLE = {
    'scan': 'scan',
    'proactive': 'scan',
    'review': 'review',
    'reaction_review': 'reaction_review',
    'judge_batch': 'judge',
}
_RUN_ERRORS = ('scan_error', 'self_review_error', 'reaction_review_error')
_RUN_EVENTS = ('scan', 'said', 'propose', 'enqueue', 'self_review', 'reaction_review', *_RUN_ERRORS)
_RUN_OPEN = ('reserved', 'running')


def _run_events(store, agent_key: str, since: float) -> list:
    """Pulse events of the assistant since `since`, oldest first. A store that never ran a pulse has
    no such table and yields []."""
    placeholders = ', '.join('?' for _kind in _RUN_EVENTS)
    query = (
        'SELECT context_ref, kind, reason, payload_json, created_at FROM agent_pulse_events'
        f' WHERE agent_key = ? AND created_at >= ? AND kind IN ({placeholders}) ORDER BY id'
    )
    try:
        with closing(store._conn()) as conn:
            fetched = conn.execute(query, (agent_key, since, *_RUN_EVENTS)).fetchall()
    except sqlite3.OperationalError:
        return []
    events = []
    for row in fetched:
        try:
            payload = json.loads(row['payload_json'] or '{}')
        except ValueError:
            payload = {}
        events.append(
            {
                'context_ref': row['context_ref'],
                'kind': row['kind'],
                'reason': row['reason'] or '',
                'payload': payload if isinstance(payload, dict) else {},
                'at': float(row['created_at'] or 0),
            }
        )
    return events


def _run_outcome(ev: Optional[dict], side: dict) -> tuple:
    """(outcome, result text, failure reason) of a run, from the event that closed it. `side` maps
    the other event kinds the same run wrote to their payloads. Without a closing event nothing is
    guessed."""
    if ev is None:
        return None, '', ''
    kind, payload = ev['kind'], ev['payload']
    if kind in _RUN_ERRORS:
        return None, '', _excerpt(ev['reason'], 200)
    if kind == 'self_review':
        return {'code': 'reviewed', 'n': int(payload.get('applied') or 0)}, '', ''
    if kind != 'scan':
        return None, '', ''
    decided = payload.get('result')
    action = decided.get('action') if isinstance(decided, dict) else None
    work = (side.get('said') or {}).get('did') or []
    if isinstance(work, list):
        work_text = _excerpt('; '.join(str(item) for item in work if item), DID_CHARS)
        if work_text:
            # Real work is what the owner wants on record, whatever else the run chose to do.
            return {'code': 'did'}, work_text, ''
    if action == 'say':
        delivered = decided.get('message_id') is not None
        return {'code': 'said' if delivered else 'held'}, '', ''
    if action in ('propose', 'enqueue'):
        code = 'proposed' if action == 'propose' else 'enqueued'
        return {'code': code}, _excerpt((side.get(action) or {}).get('title'), 200), ''
    return {'code': 'none'}, '', ''


def _run_jobs(
    agent_key: str,
    slug: str,
    brain_keys: Any,
    goals,
    sessions,
    window: int = GOAL_LIMIT,
    flags: Optional[dict] = None,
) -> list:
    """A card for each run the assistant began by itself, from the ledger rows the daily figure
    counts (`agent_budget.runs`): looking around, reviewing a reaction or itself, weighing a message
    to the owner. Still going: In progress. Ended: Done with what it led to (work, a message, a
    proposal, nothing); broken: Done and failed. `window` 0 keeps only runs still going (the badge)."""
    if goals is None or not agent_key or not hasattr(goals, '_conn'):
        return []
    import agent_budget

    rows = agent_budget.runs(goals, agent_key, max(0, window) + 1)
    rows = _trim_finished(
        rows, window, lambda r: r['status'] not in _RUN_OPEN, flags, flag=window > 0
    )
    if not rows:
        return []
    closers, siblings = {}, {}
    earliest = min(float(row['created_at'] or 0) for row in rows)
    for ev in _run_events(goals, agent_key, earliest):
        call_id = ev['payload'].get('call_id')
        if call_id is None:
            # A run's events share its context and clock reading (the host stamps them with `now`).
            siblings.setdefault((ev['context_ref'], ev['at']), {})[ev['kind']] = ev['payload']
        else:
            closers[int(call_id)] = ev
    dm_session = None
    cards = []
    for row in rows:
        status = str(row['status'] or '')
        context = str(row['context_ref'] or '')
        live = status in _RUN_OPEN
        failed = status in ('error', 'interrupted')
        closer = closers.get(int(row['id']))
        related = siblings.get((context, float(row['created_at'] or 0)), {}) if closer else {}
        outcome, result, why = _run_outcome(closer, related)
        target = None
        if context.startswith('team:'):
            target = {'kind': 'team', 'team_id': context[len('team:') :], 'task_id': ''}
        elif context.startswith('dm:'):
            if dm_session is None:
                dm_session = report_session(agent_key, slug, brain_keys, sessions, goals) or ''
            if dm_session:
                target = {'kind': 'chat', 'session_id': dm_session}
        quiet = live or failed
        cards.append(
            _card(
                f'run:{row["id"]}',
                'auto',
                bucket='running' if live else 'done',
                status=status,
                source_id=context,
                title_code=_RUN_TITLE.get(str(row['purpose'] or ''), 'scan'),
                kind='auto_run',
                outcome=None if quiet else outcome,
                result='' if quiet else result,
                reason=why if failed else '',
                failed=failed,
                updated_at=float(row['settled_at'] or row['created_at'] or 0),
                open=target,
                # A run ends within minutes and has no cancel route: no pretend button.
            )
        )
    return cards


# ----- workflow source -----


def _step_mine(step: dict, slug: str, agent_key: str) -> bool:
    if step.get('agent_slug') != slug:
        return False
    stamped = step.get('agent_key')
    # A step stamped with a different key was run by an earlier assistant under the same slug.
    return not (agent_key and stamped and stamped != agent_key)


def _step_state(step: dict) -> str:
    if step.get('error'):
        return 'error'
    if step.get('output') or step.get('verified') is not None:
        return 'done'
    return 'running'


def _workflow_jobs(
    agent_key: str,
    slug: str,
    root: str,
    runs,
    window: int = GOAL_LIMIT,
    flags: Optional[dict] = None,
    steps_of=None,
    now: Optional[float] = None,
) -> list:
    """A card for each workflow run the assistant took part in. Bucket follows the run: running,
    waiting for review (Needs you), done, error (Done, failed). `steps_of(workflow_slug)` gives the
    workflow's step count, for "2/4 steps"."""
    if runs is None or not slug:
        return []
    rows = runs.runs_of_agent(root, slug, finished_limit=max(0, window) + 1)
    rows = _trim_finished(rows, window, lambda r: r.get('status') in ('done', 'error'), flags)
    cards = []
    for run in rows:
        steps = run.get('steps') or []
        mine = [step for step in steps if _step_mine(step, slug, agent_key)]
        if mine:
            cards.append(_workflow_card(run, steps, mine, (slug, agent_key, steps_of, now)))
    return cards


def _workflow_card(run: dict, steps: list, mine: list, context: tuple) -> dict:
    slug, agent_key, steps_of, now = context
    status = str(run.get('status') or '')
    workflow = run.get('slug') or ''
    stale = False
    if status == 'running':
        age = (now if now is not None else time.time()) - float(run.get('started_at') or 0)
        stale = age > STALE_RUN
    bucket = 'needs_you' if stale else _RUN_BUCKET.get(status, 'waiting')
    planned = None
    if steps_of is not None:
        try:
            planned = steps_of(workflow)
        except Exception:  # noqa: BLE001
            planned = None
    states = [_step_state(step) for step in steps]
    in_flight = [step for step, state in zip(steps, states) if state == 'running']
    follow_up = None
    if stale:
        follow_up = {'code': 'wf_stale'}
    elif status == 'running' and in_flight:
        current = in_flight[-1]
        own = _step_mine(current, slug, agent_key)
        follow_up = {
            'code': 'wf_mine' if own else 'wf_other',
            'n': int(current.get('i', 0)) + 1,
            'agent': '' if own else str(current.get('agent') or ''),
        }
    elif status == 'waiting':
        follow_up = {'code': 'wf_review'}
    latest = mine[-1]
    progress = None
    if planned or steps:
        progress = {'done': states.count('done'), 'total': planned or len(steps)}
    result = ''
    if status in ('done', 'waiting') and latest.get('output'):
        result = _excerpt(latest.get('output'))
    failure = ''
    if status == 'error':
        failure = _excerpt(run.get('error') or latest.get('error'), 200)
    name = run.get('name') or workflow
    return _card(
        f'workflow:{run["id"]}',
        'workflow',
        bucket=bucket,
        status=status,
        title=name,
        source_id=workflow,
        source_label=name,
        roles=['worker'],
        kind='workflow',
        progress=progress,
        my_steps=[
            {'kind': 'work', 'i': int(step.get('i', 0)) + 1, 'status': _step_state(step)}
            for step in mine
        ],
        result=result,
        reason=failure,
        next=follow_up,
        failed=status == 'error',
        updated_at=float(run.get('finished_at') or run.get('started_at') or 0),
        open={
            'kind': 'workflow',
            'slug': workflow,
            'session_id': run.get('session_id') or '',
            'run_id': run['id'],
        },
        # A run has no cancel route of its own (it is stopped from its chat).
    )


# ----- schedule source -----


def _reminder_card(item: dict, now: float) -> dict:
    running = bool(item.get('running'))
    error = '' if running else _excerpt(item.get('error'), 200)
    if running:
        follow_up = None
    elif item.get('status') == 'paused':
        follow_up = {'code': 'sched_paused'}
    else:
        follow_up = {'code': 'sched_next', 'at': float(item.get('due_at') or 0)}
    cron = item.get('cron_human')
    return _card(
        f'reminder:{item.get("id")}',
        'schedule',
        bucket='running' if running else 'waiting',
        status=str(item.get('status') or ''),
        title=str(item.get('label') or '').strip() or _excerpt(item.get('text'), 120),
        source_id=str(item.get('id') or ''),
        kind='schedule',
        repeat={'text': str(cron or '')} if cron else None,
        result='' if (running or error) else _excerpt(item.get('result'), 200),
        last_error=error,
        next=follow_up,
        failed=False,
        updated_at=now if running else float(item.get('fired_at') or 0),
        open={'kind': 'tasks'},
    )


def _loop_card(item: dict, now: float) -> dict:
    running = bool(item.get('running'))
    enabled = bool(item.get('enabled'))
    paused_why = str(item.get('auto_paused_reason') or '')
    if running:
        bucket, follow_up, state = 'running', None, 'running'
    elif not enabled:
        bucket, follow_up, state = 'waiting', {'code': 'loop_off'}, 'off'
    elif paused_why:
        bucket, follow_up, state = 'needs_you', {'code': 'loop_paused'}, 'on'
    else:
        bucket, state = 'waiting', 'on'
        follow_up = {'code': 'sched_next', 'at': float(item.get('next_run') or 0)}
    minutes = int(item.get('interval_min') or 0)
    return _card(
        f'loop:{item.get("slug")}',
        'schedule',
        bucket=bucket,
        status=state,
        title=str(item.get('name') or item.get('slug') or ''),
        source_id=str(item.get('slug') or ''),
        kind='loop',
        repeat={'every_min': minutes} if minutes > 0 else None,
        result='' if running else _excerpt(item.get('last_summary'), 200),
        last_error=_excerpt(paused_why, 200) if paused_why and not running else '',
        next=follow_up,
        failed=False,
        updated_at=now if running else float(item.get('last_run') or 0),
        open={'kind': 'tasks'},
    )




# ----- one page of jobs -----


def _schedule_jobs(slug: str, schedules: Any, now: float) -> list:
    """One card per reminder or loop that runs as this assistant. `schedules`: {"reminders": live reminder views,
    "loops": loop views} of the brain, or a function returning that (read errors then land in `errors`).

    They repeat, so none is ever Done: In progress while a run is going, Needs you for a loop that paused itself after
    failures, Waiting otherwise, with when it runs next, or that it is switched off (the owner turns it back on from
    the Tasks page, which "Open" leads to)."""
    out: list = []
    if callable(schedules):
        schedules = schedules()
    if not schedules or not slug:
        return out
    for r in schedules.get("reminders") or []:
        if str(r.get("agent") or "") != slug:
            continue
        running = bool(r.get("running"))
        err = "" if running else _excerpt(r.get("error"), 200)
        if running:
            nxt = None
        elif r.get("status") == "paused":
            nxt = {"code": "sched_paused"}
        else:
            nxt = {"code": "sched_next", "at": float(r.get("due_at") or 0)}
        out.append({
            "id": f"reminder:{r.get('id')}", "source": "schedule", "source_id": str(r.get("id") or ""),
            "source_label": "", "title": str(r.get("label") or "").strip() or _excerpt(r.get("text"), 120),
            "status": str(r.get("status") or ""), "bucket": "running" if running else "waiting", "roles": [],
            "kind": "schedule", "link_token": "", "progress": None, "my_steps": [],
            "repeat": {"text": str(r.get("cron_human") or "")} if r.get("cron_human") else None,
            "result": "" if (running or err) else _excerpt(r.get("result"), 200), "reason": "",
            "last_error": err, "next": nxt, "queue_pos": None, "cancelled": False, "failed": False,
            "updated_at": now if running else float(r.get("fired_at") or 0),
            "open": {"kind": "tasks"}, "cancel": None, "priority": None,
        })
    for lp in schedules.get("loops") or []:
        if str(lp.get("agent") or "") != slug:
            continue
        running = bool(lp.get("running"))
        stopped = str(lp.get("auto_paused_reason") or "")
        if running:
            bucket, nxt = "running", None
        elif not lp.get("enabled"):
            bucket, nxt = "waiting", {"code": "loop_off"}
        elif stopped:
            bucket, nxt = "needs_you", {"code": "loop_paused"}
        else:
            bucket, nxt = "waiting", {"code": "sched_next", "at": float(lp.get("next_run") or 0)}
        every = int(lp.get("interval_min") or 0)
        out.append({
            "id": f"loop:{lp.get('slug')}", "source": "schedule", "source_id": str(lp.get("slug") or ""),
            "source_label": "", "title": str(lp.get("name") or lp.get("slug") or ""),
            "status": "running" if running else ("off" if not lp.get("enabled") else "on"), "bucket": bucket,
            "roles": [], "kind": "loop", "link_token": "", "progress": None, "my_steps": [],
            "repeat": {"every_min": every} if every > 0 else None,
            "result": "" if running else _excerpt(lp.get("last_summary"), 200), "reason": "",
            "last_error": _excerpt(stopped, 200) if (stopped and not running) else "", "next": nxt,
            "queue_pos": None, "cancelled": False, "failed": False,
            "updated_at": now if running else float(lp.get("last_run") or 0),
            "open": {"kind": "tasks"}, "cancel": None, "priority": None,
        })
    return out


def _cursor(cursor: Any) -> int:
    try:
        return max(0, int(str(cursor or '0')))
    except (TypeError, ValueError):
        return 0


def _keep_for_badge(job: dict, done_since: float) -> bool:
    """The light count drops finished jobs, except those finished since `done_since`. A schedule
    mostly waits for its hour and never finishes, so on the assistant card it only counts while it
    runs; otherwise every assistant with a daily job would show an orange dot all day."""
    if job['source'] == 'schedule' and job['bucket'] != 'running':
        return False
    if job['bucket'] != 'done':
        return True
    return (
        bool(done_since) and not job.get('cancelled') and (job.get('updated_at') or 0) >= done_since
    )


def _tally(jobs: list, field: str, names: tuple) -> dict:
    counts = dict.fromkeys(names, 0)
    for job in jobs:
        if job[field] in counts:
            counts[job[field]] += 1
    return counts


def collect(
    agent_key: str,
    slug: str,
    root: str,
    *,
    brain_keys: Any = None,
    teams=None,
    tasks=None,
    sessions=None,
    goals=None,
    principal=None,
    now: Optional[float] = None,
    source: str = 'all',
    bucket: str = '',
    cursor: Any = None,
    limit: int = PAGE,
    history: bool = True,
    kanban_rows: Optional[list] = None,
    resolve: bool = True,
    done_since: float = 0,
    marks: Optional[dict] = None,
    runs=None,
    steps_of=None,
    schedules: Any = None,
    team_memo: Optional[dict] = None,
    team_live: Optional[dict] = None,
) -> dict:
    """One page of an assistant's jobs.

    Returns {"jobs": the page, "counts": {bucket: n} within the source filter, "source_counts":
    {source: n}, "total", "next": cursor of the following page or None, "counts_partial": {"done":
    bool}, "errors"}. A broken source does not hide the others: it is listed in `errors` so the page
    can say what is missing instead of going quiet.

    `history=False` drops finished jobs (the light count for the badge on the assistant card); with
    `done_since` it keeps jobs finished since then (reading only the newest few per source) for the
    green "just finished" dot.

    `team_live` is the bulk team read made for every assistant (see the function `team_live`); it is
    only used for that count, i.e. `history=False` with `done_since`."""
    offset = _cursor(cursor)
    size = max(1, min(MAX_PAGE, int(limit or PAGE)))
    # Finished jobs always sort last, so offset + size + 1 newest finished jobs per source are
    # enough to fill this page and know whether another follows.
    window = offset + size + 1 if history else 0
    fresh = FRESH_WINDOW if (done_since and not history) else 0
    team_floor = TEAM_HISTORY if history else fresh
    goal_floor = GOAL_LIMIT if history else fresh
    flags: dict = {}

    def team_cards():
        bulk = team_live if fresh else None
        return _team_jobs(
            agent_key, root, teams, tasks, max(window, team_floor), flags, team_memo, bulk
        )

    def chat_cards():
        keep_done = history or bool(fresh)
        return _kanban_jobs(
            agent_key, slug, root, brain_keys, tasks, sessions, goals, keep_done, kanban_rows
        )

    def goal_cards():
        return _auto_jobs(agent_key, goals, principal, max(window, goal_floor), flags)

    def self_run_cards():
        # Finished self-runs are a record for the tab, not a "just finished" for the avatar dot.
        run_window = max(window, GOAL_LIMIT) if history else 0
        return _run_jobs(agent_key, slug, brain_keys, goals, sessions, run_window, flags)

    def workflow_cards():
        return _workflow_jobs(
            agent_key, slug, root, runs, max(window, goal_floor), flags, steps_of, now
        )

    def schedule_cards():
        return _schedule_jobs(slug, schedules, now if now is not None else time.time())

    readers = (
        ('team', team_cards),
        ('chat', chat_cards),
        ('auto', goal_cards),
        ('auto', self_run_cards),
        ('workflow', workflow_cards),
        ('schedule', schedule_cards),
    )
    jobs, errors = [], []
    for name, read in readers:
        try:
            jobs.extend(read())
        except Exception as ex:  # noqa: BLE001
            errors.append({'source': name, 'error': f'{type(ex).__name__}: {str(ex)[:200]}'})
    if not history:
        jobs = [job for job in jobs if _keep_for_badge(job, done_since)]
    archived: list = []
    if marks is not None:
        # Finished jobs the owner marked Done move to the archive list; deleted ones disappear.
        import job_marks

        jobs, archived = job_marks.split(jobs, marks)
    source_counts = _tally(jobs, 'source', SOURCES)
    if source in SOURCES:
        jobs = [job for job in jobs if job['source'] == source]
    counts = _tally(jobs, 'bucket', BUCKETS)
    failed_recent = 0
    if done_since:
        failed_recent = sum(1 for job in jobs if job['bucket'] == 'done' and job.get('failed'))
    if bucket in BUCKETS:
        jobs = [job for job in jobs if job['bucket'] == bucket]
    jobs.sort(
        key=lambda job: (_ORDER.get(job['bucket'], 9), -(job.get('updated_at') or 0), job['id'])
    )
    page = jobs[offset : offset + size]
    if resolve:
        for job in page:
            token = job.get('link_token')
            if token:
                found = resolve_link(token, root, tasks=tasks, goals=goals, principal=principal)
                job['link'] = found or {'id': token, 'title': '', 'open': None, 'missing': True}
    following = offset + size
    out = {
        'jobs': page,
        'counts': counts,
        'source_counts': source_counts,
        'total': len(jobs),
        'next': str(following) if following < len(jobs) else None,
        'counts_partial': {'done': bool(flags.get('done_more'))},
        'errors': errors,
        'at': now if now is not None else time.time(),
    }
    if done_since:
        out['failed_recent'] = failed_recent
    if marks is not None:
        out['archived'] = archived
    return out


def _live_kanban(tasks, root: str, since: float) -> list:
    """Kanban jobs that can still matter to a badge: open, asking for input, or finished since."""
    if callable(getattr(tasks, 'live_tasks', None)):
        # The store filters for us instead of building the whole board.
        return tasks.live_tasks(root, since, NEEDS_INPUT, KANBAN_LIMIT)
    if tasks is None:
        return []
    board = tasks.list_tasks(root, include_archived=False, limit=KANBAN_LIMIT)
    kept = []
    for task in board:
        status = task.get('status')
        if (
            status not in ('done', 'cancelled', 'archived')
            or NEEDS_INPUT in str(task.get('result') or '')
            or (status == 'done' and float(task.get('updated_at') or 0) >= since)
        ):
            kept.append(task)
    return kept


def active_counts(
    agents: dict,
    root: str,
    *,
    brain_keys: Any = None,
    teams=None,
    tasks=None,
    sessions=None,
    goals=None,
    principal=None,
    now: Optional[float] = None,
    marks: Optional[dict] = None,
    runs=None,
    schedules: Any = None,
) -> dict:
    """{slug: {"running", "needs_you", "waiting", "done", "failed"}} for the badge and status dot on
    each assistant card. "done" and "failed" only count jobs that ended in the last DONE_FRESH
    seconds. Kept light: Kanban is read once for the whole brain and each source only reads its
    newest finished jobs. An assistant with nothing is absent. `agents` is {slug: agent_key or ""}.

    `marks` (job_marks) are the owner's marks the Jobs tab applies. Without them a finished job the
    owner archived or deleted still lit the green dot (or the red one if it failed) while the tab no
    longer listed it, so the card and the tab disagreed."""
    since = (now if now is not None else time.time()) - DONE_FRESH
    kanban = _live_kanban(tasks, root, since)
    if callable(schedules):
        try:
            schedules = schedules()  # once for every assistant of the brain
        except Exception:  # noqa: BLE001
            schedules = None
    shared_memo: dict = {}  # each team is read once for all of its members (_team_rows)
    try:
        bulk = team_live(agents, root, teams, tasks, since)  # all busy teams in a few queries
    except Exception:  # noqa: BLE001 - the per-team path still answers and reports its own errors
        bulk = None
    badges = {}
    for slug, key in agents.items():
        page = collect(
            key or '',
            slug,
            root,
            brain_keys=brain_keys,
            teams=teams if key else None,
            tasks=tasks,
            sessions=sessions,
            goals=goals if key else None,
            principal=principal,
            history=False,
            kanban_rows=kanban,
            limit=1,
            resolve=False,
            done_since=since,
            marks=marks,
            runs=runs,
            schedules=schedules,
            team_memo=shared_memo,
            team_live=bulk,
        )
        counts = page['counts']
        failed = int(page.get('failed_recent') or 0)
        if any(counts[name] for name in ('running', 'needs_you', 'waiting', 'done')):
            badges[slug] = {
                'running': counts['running'],
                'needs_you': counts['needs_you'],
                'waiting': counts['waiting'],
                'done': counts['done'] - failed,
                'failed': failed,
            }
    return badges


def verify_targets(
    agents: dict,
    exclude_slug: str,
    root: str,
    *,
    names: Optional[dict] = None,
    brain_keys: Any = None,
    teams=None,
    tasks=None,
    sessions=None,
    goals=None,
    principal=None,
    per_agent: int = 10,
    limit: int = 30,
) -> list:
    """Recent jobs of the OTHER assistants of the brain, to pick something to verify. Jobs the
    verifier itself takes part in are left out."""
    board = (
        tasks.list_tasks(root, include_archived=False, limit=KANBAN_LIMIT)
        if tasks is not None
        else []
    )
    labels = names or {}

    def page_of(slug: str, key: str, size: int, memo: Optional[dict]) -> list:
        return collect(
            key,
            slug,
            root,
            brain_keys=brain_keys,
            teams=teams if key else None,
            tasks=tasks,
            sessions=sessions,
            goals=goals if key else None,
            principal=principal,
            kanban_rows=board,
            limit=size,
            resolve=False,
            team_memo=memo,
        )['jobs']

    own = set()
    if exclude_slug in agents:
        own = {
            job['id']
            for job in page_of(exclude_slug, agents.get(exclude_slug) or '', MAX_PAGE, None)
        }
    memo: dict = {}
    seen = set()
    picks = []
    for slug, key in agents.items():
        if slug == exclude_slug:
            continue
        for job in page_of(slug, key or '', per_agent, memo):
            # A self-run cannot be handed to another assistant to verify (resolve_link knows nothing of it).
            if job['id'] in seen or job['id'] in own or job.get('kind') in ('verify', 'auto_run'):
                continue
            seen.add(job['id'])
            picks.append(
                {
                    'id': job['id'],
                    'title': job['title'],
                    'slug': slug,
                    'name': labels.get(slug) or slug,
                    'bucket': job['bucket'],
                    'source': job['source'],
                    'updated_at': job.get('updated_at') or 0,
                }
            )
    picks.sort(key=lambda pick: -(pick['updated_at'] or 0))
    return picks[: max(1, int(limit))]


# ----- the key of a directly assigned job -----
ASSIGN_PREFIX = 'agent:'


def clean_nonce(nonce: Any) -> str:
    return re.sub(r'[^A-Za-z0-9_-]', '', str(nonce or ''))[:64]


def assign_key(agent_key: str, slug: str, nonce: str, kind: str = 'task', link: str = '') -> str:
    """Idempotency key of a job given to an assistant: `agent:<key>:<slug>:<nonce>`; a verification
    job is `agent:<key>:<slug>:v:<nonce>`, or `agent:<key>:<slug>:v:<kind>.<id>:<nonce>` when it
    names the checked item. The key outlives rewrites of the metadata and even of the job text, so
    it records whose job it is, what type, what it checks, and it stops a double click or a resend
    after a dropped connection from making a second job."""
    token = clean_nonce(nonce)
    if not token:
        raise ValueError('nonce rỗng sau khi lọc')
    segments = [agent_key, slug]
    if kind == 'verify':
        segments.append('v')
        checked = clean_link(link)
        if checked:
            segments.append(checked.replace(':', '.', 1))
    segments.append(token)
    return ASSIGN_PREFIX + ':'.join(segments)


def parse_assign(key: Any) -> Optional[dict]:
    """{agent_key, slug, kind, link, nonce} of an assigned-job key, None for any other key."""
    text = str(key or '')
    if not text.startswith(ASSIGN_PREFIX):
        return None
    fields = text[len(ASSIGN_PREFIX) :].split(':')
    if len(fields) < 3 or not fields[0] or not fields[1]:
        return None
    verify = len(fields) >= 4 and fields[2] == 'v'
    link = ''
    if verify and len(fields) >= 5 and '.' in fields[3]:
        link = clean_link(fields[3].replace('.', ':', 1))
    return {
        'agent_key': fields[0],
        'slug': fields[1],
        'kind': 'verify' if verify else 'task',
        'link': link,
        'nonce': fields[-1],
    }


def parse_assign_key(key: Any) -> Optional[tuple]:
    """(agent_key, slug) of an assigned-job key, None for any other key."""
    parsed = parse_assign(key)
    if parsed is None:
        return None
    return parsed['agent_key'], parsed['slug']


def assigned_key(task: dict) -> Optional[str]:
    parsed = parse_assign(task.get('idempotency_key'))
    return parsed['agent_key'] if parsed else None


def assign_title(agent_name: str, text: str) -> str:
    """Title of a job given to an assistant. Kanban merges open jobs with the SAME title in a brain,
    so the assistant's name rides along: "Write a post" for two assistants stays two jobs, and the
    Jobs board shows at a glance who does it."""
    request = ' '.join(str(text or '').split())
    return f'{request[:120]} · {str(agent_name or "").strip()[:40]}'.strip(' ·')
