"""Team learning (T3 part L): the reaction review turn, and self-review that applies and rolls back its own changes.

Design notes: team-adaptive sections 3.2-3.4, 4.4, 6.4, 8 and 9; contract team-chat-t3-contract
section 3; walkthrough in team-chat-t3-learn.

Reaction review. The owner reacted to an assistant's message (an emoji, quality reasons, a speak or
stay-quiet axis, a comment). The T2 projector folds those into one `reaction_review` wake reason and
this host serves it: take the assistant's busy lock without waiting (a busy agent leaves the reason
pending and costs no attempt), spend from the daily budget (out of budget shows "Chờ hạn mức"),
claim the reason, then ask the assistant's own engine for one strict JSON verdict, text only.
- keep: nothing is sent, the reactions read "Không cần đổi".
- lesson: one lesson scoped to this context is stored, the reactions read "Đã điều chỉnh".
- ask_back / revise: a NEW message (the old one is never edited). It still has to pass the
  speak/wait/silent judge, and only a message that really went out counts as adjusted.
A malformed answer, or one citing sources that were not offered, ends the turn as an error and the
reason goes back to pending. Every consumed reaction gets a status, a WS packet goes out, and the
decision lands in `agent_pulse_events` together with its source codes.

Self-review, only while resonance is on: needs 6 new speak/silent labels or 5 new useful signals since
`resumed_at` (and since the previous review), and at least 24 hours since the last one. The model may
pick up to 3 changes from a closed list (offset, eagerness, lesson add, remove, promote), each citing
evidence it was shown. They apply at once with before/after recorded, open an observation window in
the pulse module (`agent_pulse.apply_policy_change`) and roll back through the reverter registered
there. A change rolled back in the last 14 days is not tried again, and a setting the owner holds is
left alone. Ideas outside that list (permissions, owner rules, code, skills, workflows, structure)
become proposals for the owner. Learning never grants a permission or raises a cap.

A reaction is learned from once: sources consumed by a reaction review (`agent_wake_sources.consumed_at`)
or still waiting in one are invisible to self-review, and what self-review used goes to
`agent_review_consumed`.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import secrets
import sys
import time
from contextlib import closing
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

import agent_lessons as AL

try:
    # Route signatures are string annotations, so FastAPI resolves this name from the module.
    from fastapi import Request
except ImportError:  # pragma: no cover - plain unit tests run without fastapi
    Request = Any  # type: ignore

_DAY_S = 86400.0

REVIEW_OUTCOMES = ('keep', 'ask_back', 'revise', 'lesson')
_NEW_MESSAGE_OUTCOMES = ('ask_back', 'revise')
REVIEW_LESSON_KINDS = ('presentation', 'method')
_REVIEW_FIELDS = frozenset({'outcome', 'message', 'lesson', 'consumed', 'reason'})
SELF_CHANGE_KINDS = ('offset_set', 'eagerness_set', 'lesson_add', 'lesson_remove', 'lesson_promote')
EAGERNESS_LEVELS = ('low', 'medium', 'high')
OWNER_PROPOSAL_AREAS = (
    'permissions',
    'owner_rule',
    'code',
    'skill',
    'workflow',
    'structure',
    'other',
)

MAX_OFFSET = 0.25
MAX_CHANGES_PER_REVIEW = 3
MAX_MESSAGE_CHARS = 4000
MAX_EXCERPT_CHARS = 1200
MAX_EVIDENCE_ROWS = 40

REVIEW_TIMEOUT_S = 600.0
MIN_NEW_LABELS = 6
MIN_NEW_SIGNALS = 5
SELF_REVIEW_INTERVAL_S = _DAY_S
SELF_RETRY_AFTER_S = 3600.0
REVERT_MEMORY_S = 14 * _DAY_S
# A change still marked `applying` after this long belongs to a process that died mid-apply.
STUCK_APPLYING_S = 600.0
# Out of budget: look at the reason again after 10 minutes rather than on every 30 second tick.
QUOTA_RETRY_S = 600.0
# The engine could not be built: retry after 5 minutes.
ENGINE_RETRY_S = 300.0
# How often one agent is checked for a due self-review.
_DUE_CHECK_EVERY_S = 600.0

SELF_SOURCE_PREFIX = 'self_review:'
# Judge silence codes that mean "never judged, a limit was hit", as opposed to "chose to stay quiet".
CAP_SILENCE_CODES = ('waiting_quota', 'judge_cap', 'server_ceiling')

_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS agent_review_state(
  agent_key TEXT PRIMARY KEY,
  last_review_at REAL,
  last_attempt_at REAL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_review_changes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  review_ref TEXT NOT NULL,
  agent_key TEXT NOT NULL,
  context_ref TEXT NOT NULL,
  kind TEXT NOT NULL,
  signature TEXT NOT NULL,
  before_json TEXT NOT NULL DEFAULT '{}',
  after_json TEXT NOT NULL DEFAULT '{}',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  why TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  reject_reason TEXT NOT NULL DEFAULT '',
  policy_change_id INTEGER,
  created_at REAL NOT NULL,
  reverted_at REAL,
  revert_reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS agent_review_changes_key
  ON agent_review_changes(agent_key, id);
CREATE INDEX IF NOT EXISTS agent_review_changes_sig
  ON agent_review_changes(agent_key, signature, status);
CREATE TABLE IF NOT EXISTS agent_review_consumed(
  agent_key TEXT NOT NULL,
  source_ref TEXT NOT NULL,
  review_ref TEXT NOT NULL,
  at REAL NOT NULL,
  PRIMARY KEY(agent_key, source_ref)
);
CREATE TABLE IF NOT EXISTS agent_review_proposals(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_key TEXT NOT NULL,
  review_ref TEXT NOT NULL,
  area TEXT NOT NULL,
  text TEXT NOT NULL,
  evidence_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'open',
  created_at REAL NOT NULL
);
"""
_SCHEMA_DONE: set = set()

_TEAM_JUDGE_CALLS_SQL = (
    'SELECT COUNT(*) FROM agent_calls '
    "WHERE purpose = 'judge_batch' AND context_ref = ? AND agent_key = '' "
    "AND status <> 'refunded' AND created_at >= ?"
)
_STUCK_CLAIMS_SQL = (
    'SELECT id FROM agent_wake_reasons '
    "WHERE code = 'reaction_review' AND status = 'claimed' AND updated_at < ?"
)
_PENDING_REVIEWS_SQL = (
    'SELECT * FROM agent_wake_reasons '
    "WHERE code = 'reaction_review' AND status = 'pending' ORDER BY id LIMIT ?"
)
_UPSERT_STATE_SQL = (
    'INSERT INTO agent_review_state (agent_key, last_review_at, last_attempt_at, updated_at) '
    'VALUES (?, ?, ?, ?) '
    'ON CONFLICT(agent_key) DO UPDATE SET '
    'last_attempt_at = excluded.last_attempt_at, '
    'last_review_at = COALESCE(excluded.last_review_at, agent_review_state.last_review_at), '
    'updated_at = excluded.updated_at'
)
_SELF_CONSUMED_SQL = 'SELECT source_ref FROM agent_review_consumed WHERE agent_key = ?'
# Sources a reaction review already consumed.
_REACTION_CONSUMED_SQL = (
    'SELECT src.source_ref FROM agent_wake_sources AS src '
    'JOIN agent_wake_reasons AS wr ON wr.id = src.reason_id '
    "WHERE wr.agent_key = ? AND wr.code = 'reaction_review' AND src.consumed_at IS NOT NULL"
)
# Sources still attached to an unfinished reaction review (pending or running, quota waits included).
_REACTION_OPEN_SQL = (
    'SELECT src.source_ref FROM agent_wake_sources AS src '
    'JOIN agent_wake_reasons AS wr ON wr.id = src.reason_id '
    "WHERE wr.agent_key = ? AND wr.code = 'reaction_review' "
    "AND wr.status IN ('pending', 'claimed') "
    'AND src.removed_at IS NULL AND src.consumed_at IS NULL'
)
_REVERTED_LATELY_SQL = (
    'SELECT 1 FROM agent_review_changes '
    "WHERE agent_key = ? AND signature = ? AND status = 'reverted' AND reverted_at >= ?"
)
_INSERT_CHANGE_SQL = (
    'INSERT INTO agent_review_changes (review_ref, agent_key, context_ref, kind, signature, '
    'before_json, after_json, evidence_json, why, status, reject_reason, created_at) '
    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'
)
_INSERT_PROPOSAL_SQL = (
    'INSERT INTO agent_review_proposals '
    '(agent_key, review_ref, area, text, evidence_json, created_at) VALUES (?, ?, ?, ?, ?, ?)'
)
_MARK_INTERRUPTED_SQL = (
    "UPDATE agent_review_changes SET status = 'interrupted', reject_reason = 'crash' "
    "WHERE status = 'applying' AND created_at < ?"
)
_WATCHED_CHANGES_SQL = (
    'SELECT * FROM agent_review_changes '
    "WHERE status IN ('applied', 'kept') AND policy_change_id IS NOT NULL"
)
_RECENT_CHANGES_SQL = (
    'SELECT * FROM agent_review_changes '
    "WHERE agent_key = ? AND status <> 'applying' ORDER BY id DESC LIMIT 15"
)
_RECENT_PROPOSALS_SQL = (
    'SELECT * FROM agent_review_proposals WHERE agent_key = ? ORDER BY id DESC LIMIT 5'
)
_OPEN_PROPOSALS_SQL = (
    'SELECT id, area, text, created_at FROM agent_review_proposals '
    "WHERE agent_key = ? AND status = 'open' ORDER BY id DESC LIMIT ?"
)

# Instructions appended to the persona for a reaction review turn (Vietnamese, the model's working language).
_REACTION_REVIEW_RULES = (
    '\n\n# LƯỢT XEM XÉT PHẢN HỒI CỦA CHỦ (reaction)\n'
    'Đây không phải chủ đang hỏi. Chủ đã thả cảm xúc, lý do hay góp ý lên tin của bạn; '
    'xem lại tin đó cùng các phản hồi bên dưới rồi chọn ĐÚNG MỘT cách xử lý:\n'
    '- keep: giữ cách làm, không gửi gì '
    '(khen, cảm xúc về sự việc được kể, hay chưa đủ rõ để đổi).\n'
    '- ask_back: gửi MỘT tin mới hỏi lại chủ cho rõ (message).\n'
    '- revise: gửi MỘT tin mới là bản sửa của tin bị phản hồi (message); '
    'không sửa đè tin cũ.\n'
    '- lesson: rút MỘT bài học cho đúng ngữ cảnh này '
    '(lesson.text một câu, lesson.kind presentation|method); không gửi tin.\n'
    'Emoji là cảm xúc, không phải chấm điểm hay mệnh lệnh: chỉ đổi khi lý do chất lượng, '
    'trục nói/im hay góp ý chữ cho thấy cần đổi. Không phải phản hồi nào cũng cần tin mới. '
    'Tin mới còn qua bộ phán xử nói/chờ/im trước khi gửi.\n'
    'consumed: các mã nguồn [rx:...] bạn đã xem xét xong trong lượt này, '
    'CHỈ lấy từ danh sách bên dưới, ít nhất một mã.\n'
    'Trả về DUY NHẤT một khối JSON đúng các khoá sau, không thêm khoá nào khác:\n'
    '{"outcome": "keep"|"ask_back"|"revise"|"lesson", "message": "...", '
    '"lesson": {"text": "...", "kind": "presentation"|"method"}, '
    '"consumed": ["rx:..."], "reason": "..."}\n'
)

# Instructions appended to the persona for a self-review turn.
_SELF_REVIEW_RULES = (
    '\n\n# TỰ RÀ SOÁT (không phải chủ đang hỏi)\n'
    'Bên dưới là bằng chứng MỚI về cách bạn tham gia: quyết định nói/chờ/im đã được chủ '
    'gắn nhãn, và tín hiệu hữu ích. Đề xuất TỐI ĐA 3 thay đổi, CHỈ từ danh sách đóng sau, '
    'mỗi thay đổi dẫn mã bằng chứng đã cho xem (evidence):\n'
    '- offset_set: đổi độ lệch ngưỡng phán xử của MỘT ngữ cảnh '
    '(context_ref, value trong -0.25..0.25; âm là dễ lên tiếng hơn, dương là kín tiếng hơn).\n'
    '- eagerness_set: đổi độ hăng hái chung (value: low|medium|high).\n'
    '- lesson_add: thêm một bài học cho MỘT ngữ cảnh '
    '(context_ref team:<id> hay dm:<mã>, text, lesson_kind speak|method|presentation|collab).\n'
    '- lesson_remove: bỏ một bài học sai hay lỗi thời (lesson_id).\n'
    '- lesson_promote: đưa một bài học lên dùng mọi nơi (lesson_id), '
    'CHỈ khi bằng chứng đến từ ít nhất 2 ngữ cảnh khác nhau.\n'
    'Không đổi quyền, luật của chủ, mã, skill, workflow hay cấu trúc trợ lý: '
    'ý như vậy ghi vào proposals cho chủ quyết. '
    'Không đủ bằng chứng thì changes rỗng (đó là kết quả tốt). '
    'Nhiều trợ lý cùng ý không phải bằng chứng độc lập.\n'
    'Trả về DUY NHẤT một khối JSON:\n'
    '{"changes": [{"kind": "...", "context_ref": "...", "value": ..., "text": "...", '
    '"lesson_kind": "...", "lesson_id": 0, "evidence": ["decision:1", "rx:dm:2"], '
    '"why": "..."}], "proposals": [{"area": '
    '"permissions|owner_rule|code|skill|workflow|structure|other", "text": "...", '
    '"evidence": ["..."]}], "reason": "..."}\n'
)

_JSON_SPAN = re.compile(r'\{.*\}', re.S)
_SPACES = re.compile(r'\s+')

# Optional details of an applied review effect that are copied into the pulse event.
_EFFECT_DETAILS = ('lesson_id', 'decision_id', 'verdict', 'message_id', 'error')
_LESSON_VIEW_FIELDS = (
    'id',
    'scope',
    'kind',
    'text',
    'source',
    'source_refs',
    'created_at',
    'promoted_from',
)


# Small helpers.


def _next_day(now: float) -> float:
    """Local midnight that opens the day after `now`, on the same day boundary the budget counts."""
    import agent_budget

    today = agent_budget.day_start(float(now))
    # One spare hour keeps a short (DST) day from snapping back onto the same date.
    return agent_budget.day_start(today + _DAY_S + 3600.0)


def _say(vi: str, en: str) -> str:
    """Owner-facing wording in the configured language; Vietnamese if the locale helper fails."""
    try:
        import localefmt

        return localefmt.chu(vi, en)
    except Exception:  # noqa: BLE001
        return vi


def _dump_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _load_json(raw: Any, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return fallback
    return fallback if value is None else value


async def _resolve(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _warn(where: str, exc: BaseException, subject: Any = None) -> None:
    prefix = f'[learn {where}]' if subject is None else f'[learn {where}] {subject}:'
    print(f'{prefix} {type(exc).__name__}: {exc}', file=sys.stderr)


def _squash(text: Any) -> str:
    return _SPACES.sub(' ', str(text)).strip()


def _tokens(output: dict) -> dict:
    return {'tokens_in': output.get('tokens_in'), 'tokens_out': output.get('tokens_out')}


def _signature(kind: str, ctx: str, target: str) -> str:
    return f'{kind}|{ctx}|{target}'


def _in_context(row: dict, ctx: str) -> bool:
    """A change made for '*' (or no context) watches labels from every context."""
    return ctx in ('*', '') or row['context_ref'] == ctx


def _within(stamp: Any, now: float, span: float) -> bool:
    return stamp is not None and now - float(stamp) < span


def ensure(store, force: bool = False) -> None:
    """Create this module's tables, once per store file unless `force` is set."""
    marker = str(getattr(store, 'path', id(store)))
    if force or marker not in _SCHEMA_DONE:
        with closing(store._conn()) as conn:
            conn.executescript(_TABLES_SQL)
        _SCHEMA_DONE.add(marker)


# Checking what the model answered.


def _first_json_object(text: Any) -> Optional[dict]:
    found = _JSON_SPAN.search(str(text or ''))
    if found is None:
        return None
    try:
        parsed = json.loads(found.group(0))
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _text_field(data: dict, name: str) -> Optional[str]:
    """Missing or null reads as ''; a value that is not a string gives None (invalid)."""
    value = data.get(name, '')
    if value is None:
        return ''
    return value if isinstance(value, str) else None


def _review_lesson(outcome: str, raw: Any) -> tuple:
    """(lesson or None, error code or None) for the `lesson` field of a reaction review."""
    if outcome != 'lesson':
        # Other outcomes may leave the field out or send an object that is simply ignored.
        if raw in (None, {}, '') or isinstance(raw, dict):
            return None, None
        return None, 'bad_lesson'
    if not isinstance(raw, dict) or not set(raw) <= {'text', 'kind'}:
        return None, 'bad_lesson'
    body, kind = raw.get('text'), raw.get('kind')
    if not isinstance(body, str) or kind not in REVIEW_LESSON_KINDS:
        return None, 'bad_lesson'
    cleaned = AL.clean_text(body)
    if not cleaned:
        return None, 'bad_lesson'
    return {'text': cleaned, 'kind': kind}, None


def parse_review(text: Any, sources: Iterable[str]) -> tuple:
    """Strictly validate a reaction review answer (4.4): (normalised result, None) or (None, code).

    `outcome` is one of keep, ask_back, revise, lesson. `message` is a string, required for ask_back
    and revise. `lesson` is {text, kind presentation|method}, required for the lesson outcome.
    `consumed` is a non-empty list of source codes, all taken from the reason's own sources.
    `reason` is a string. Any other key makes the answer invalid."""
    data = _first_json_object(text)
    if data is None:
        return None, 'no_json'
    if not set(data) <= _REVIEW_FIELDS:
        return None, 'unknown_keys'
    outcome = data.get('outcome')
    if outcome not in REVIEW_OUTCOMES:
        return None, 'bad_outcome'
    message = _text_field(data, 'message')
    if message is None:
        return None, 'bad_message'
    why = _text_field(data, 'reason')
    if why is None:
        return None, 'bad_reason'
    consumed = data.get('consumed')
    well_formed = isinstance(consumed, list) and consumed
    if not well_formed or not all(isinstance(ref, str) for ref in consumed):
        return None, 'bad_consumed'
    offered = {str(ref) for ref in sources or []}
    if any(ref not in offered for ref in consumed):
        return None, 'consumed_not_subset'
    lesson, problem = _review_lesson(outcome, data.get('lesson'))
    if problem:
        return None, problem
    sends_message = outcome in _NEW_MESSAGE_OUTCOMES
    if sends_message and not message.strip():
        return None, 'empty_message'
    result = {
        'outcome': outcome,
        'message': message.strip()[:MAX_MESSAGE_CHARS] if sends_message else '',
        'lesson': lesson,
        'consumed': list(dict.fromkeys(consumed)),
        'reason': why.strip()[:300],
    }
    return result, None


def parse_self_review(text: Any) -> tuple:
    """Self-review answer: ({changes, proposals, reason}, None), or (None, code) when malformed."""
    data = _first_json_object(text)
    if data is None:
        return None, 'no_json'
    changes = data.get('changes', [])
    proposals = data.get('proposals', [])
    if not (isinstance(changes, list) and isinstance(proposals, list)):
        return None, 'bad_lists'
    if any(not isinstance(item, dict) for item in changes + proposals):
        return None, 'bad_items'
    summary = str(data.get('reason') or '')[:300]
    return {'changes': changes, 'proposals': proposals, 'reason': summary}, None


# Bridge to the speak/wait/silent judge (part J).


def _silent(reason: str) -> dict:
    return {'verdict': 'silent', 'reason': reason, 'decision_id': None}


def _labeled_row(row: dict, stamp: float) -> dict:
    return {
        'id': int(row['id']),
        'context_ref': row['context_ref'],
        'verdict': row['verdict'],
        'label': row['label'],
        'label_at': stamp,
        'excerpt': str(row.get('excerpt') or '')[:300],
        'reason': str(row.get('reason') or '')[:200],
        'label_source': str(row.get('label_source') or ''),
    }


class JudgeAdapter:
    """Lazy bridge to `agent_judge`. When the module is missing or not wired yet, judging answers
    `silent` with `judge_unavailable` (so nothing is sent), reads come back empty, and writes raise.
    Tests swap in a fake with the same methods."""

    def _module(self):
        try:
            import agent_judge  # noqa: WPS433
        except ImportError:
            return None
        return agent_judge

    def _writable(self):
        module = self._module()
        if module is None:
            raise RuntimeError('judge_unavailable')
        return module

    def _decision_store(self):
        module = self._module()
        if module is None:
            return None
        try:
            judge = module.default()
        except Exception:  # noqa: BLE001
            return None
        return None if judge is None else judge.store(False)

    async def proactive(self, *, agent_key, context_ref, draft, source_event, origin, payload=None):
        module = self._module()
        decide = None if module is None else getattr(module, 'judge_proactive', None)
        if decide is None:
            return _silent('judge_unavailable')
        try:
            answer = await _resolve(
                decide(
                    agent_key=agent_key,
                    context_ref=context_ref,
                    draft=draft,
                    source_event=source_event,
                    origin=origin,
                    payload=payload,
                )
            )
        except Exception as exc:  # noqa: BLE001
            return _silent(f'judge_error: {type(exc).__name__}')
        if isinstance(answer, dict) and answer.get('verdict') in ('speak', 'wait', 'silent'):
            return answer
        return _silent('judge_invalid')

    def profile(self, agent_key: str) -> dict:
        module = self._module()
        try:
            found = {} if module is None else dict(module.get_profile(agent_key))
        except Exception:  # noqa: BLE001
            found = {}
        found.setdefault('offsets', {})
        return found

    def set_offset(self, agent_key: str, context_ref: str, value: float, source: str) -> dict:
        return self._writable().set_offset(agent_key, context_ref, float(value), source)

    def set_eagerness(self, agent_key: str, value: str, source: str) -> dict:
        return self._writable().set_eagerness(agent_key, value, source)

    def labeled(self, agent_key: str, since: float) -> list:
        """Decisions of this agent that got a speak/silent label after `since`.

        Decisions on a direct address ("certain") are skipped: the agent had to answer anyway, so
        their label teaches the judge nothing."""
        decisions = self._decision_store()
        if decisions is None:
            return []
        floor = float(since)
        picked = []
        for row in decisions.decisions(agent_key, None, 500):
            if not row.get('label') or (row.get('address') or '') == 'certain':
                continue
            stamp = row.get('label_at')
            if stamp is None:
                stamp = row.get('created_at')
            if stamp is not None and float(stamp) > floor:
                picked.append(_labeled_row(row, float(stamp)))
        return picked

    def owner_held(self, agent_key: str, kind: str, context_ref: str) -> bool:
        """True when the owner holds this setting: eagerness the owner set, or an offset whose most
        recent change for that context came from the owner."""
        if kind == 'eagerness_set':
            return str(self.profile(agent_key).get('eagerness_source') or '') == 'owner'
        decisions = self._decision_store()
        if decisions is None:
            return False
        for change in decisions.changes(agent_key, 200):
            if change.get('kind') == 'offset_set' and change.get('context_ref') == context_ref:
                return str(change.get('source') or '') == 'owner'
        return False


def judge_errors(rows: Iterable[dict]) -> tuple:
    """(labelled decisions, wrong ones). Wrong means the owner's label contradicts the verdict:
    spoke when told it should be silent, or waited / stayed silent when told it should speak."""
    counted = wrong = 0
    for row in rows or []:
        label = row.get('label')
        if label == 'should_speak':
            counted += 1
            wrong += row.get('verdict') in ('silent', 'wait')
        elif label == 'should_silent':
            counted += 1
            wrong += row.get('verdict') == 'speak'
    return counted, wrong


# What the host needs from main.py.


@dataclass
class ReviewDeps:
    # () -> GoalStore over resonance.sqlite3, or None
    store: Callable[[], Any]
    # FeedbackProjector: review_source(ref) and set_review_status(ref, status, note)
    reactions: Any
    # (agent_key, context_ref, purpose) -> (engine, model, run)
    engine_for: Optional[Callable[[str, str, str], tuple]] = None
    persona: Callable[[str], str] = lambda key: ''
    try_busy: Callable[[str, str], bool] = lambda key, tok: True
    release_busy: Callable[[str, str], Any] = lambda key, tok: None
    # (agent_key, context_ref, text, meta) -> {"session_id", "message_id"} or None
    send: Optional[Callable[[str, str, str, dict], Any]] = None
    judge: Any = field(default_factory=JudgeAdapter)
    # (agent_key, purpose, at, reason_ref=) -> (ok, why); None uses agent_budget.try_spend
    budget: Optional[Callable[..., tuple]] = None
    publish: Callable[[dict], Any] = lambda ev: None
    judge_payload: Callable[[str], dict] = lambda ctx: {}
    contexts: Callable[[str], list] = lambda key: []
    legacy: Callable[[str], list] = lambda key: []
    clock: Callable[[], float] = time.time
    spawn: Callable[[Any], Any] = field(default=asyncio.ensure_future)


def _budget_from_module(store):
    def spend(key, purpose, at=None, reason_ref=None, units=1):
        import agent_budget

        return agent_budget.try_spend(
            key, purpose, at, store=store, reason_ref=reason_ref, units=units
        )

    return spend


def _source_line(src: dict, labels) -> str:
    """One reaction source as a prompt line; `labels` is the reaction_values module."""
    excerpt = _squash(src.get('message_text') or '')
    if len(excerpt) > MAX_EXCERPT_CHARS:
        excerpt = excerpt[:MAX_EXCERPT_CHARS] + '...'
    bits = [f'- [{src["source_ref"]}] về tin #{src["message_id"]}: "{excerpt}"']
    emotion = src.get('value')
    if emotion:
        bits.append(f'cảm xúc: {labels.REACTION_EMOJI.get(emotion, "")} ({emotion})')
    if src.get('reasons'):
        named = (labels.REASON_LABEL.get(code, code) for code in src['reasons'])
        bits.append('lý do: ' + ', '.join(named))
    axis = src.get('axis')
    if axis:
        bits.append('nói/im: ' + labels.AXIS_LABEL.get(axis, axis))
    if src.get('comment'):
        bits.append(f'góp ý: "{_squash(src["comment"])}"')
    if not src.get('current'):
        bits.append('(chủ đã đổi phản hồi này sau đó)')
    return ' · '.join(bits)


def _change_view(change: dict, windows: dict) -> dict:
    window = (
        windows.get(int(change['policy_change_id'])) if change.get('policy_change_id') else None
    )
    view = {name: change[name] for name in ('id', 'kind', 'context_ref')}
    view['before'] = _load_json(change['before_json'], {})
    view['after'] = _load_json(change['after_json'], {})
    view['evidence'] = _load_json(change['evidence_json'], [])
    for name in ('why', 'status', 'reject_reason', 'created_at', 'reverted_at', 'revert_reason'):
        view[name] = change[name]
    view['policy_change_id'] = change['policy_change_id']
    undoable = change['status'] in ('applied', 'kept')
    view['can_revert'] = bool(window and window.get('status') != 'reverted' and undoable)
    return view


def _proposal_view(row: dict) -> dict:
    view = {name: row[name] for name in ('id', 'area', 'text')}
    view['evidence'] = _load_json(row['evidence_json'], [])
    view['created_at'] = row['created_at']
    return view


def _review_view(event: dict) -> dict:
    view = {name: event[name] for name in ('id', 'kind', 'context_ref', 'reason', 'created_at')}
    view['status'] = (event.get('payload') or {}).get('status') or ''
    return view


class _ChangeRefused(Exception):
    """A proposed change failed a check; `code` names the check."""

    @property
    def code(self) -> str:
        return str(self.args[0])


class ReviewHost:
    def __init__(self, deps: ReviewDeps):
        self.deps = deps
        self.host_id = 'learn-' + secrets.token_hex(4)
        # WS packets from the last recover_stale_claims(), for the caller to publish on the loop.
        self.stale_events: list = []
        self._last_due_check: dict = {}
        self._reviewing_agents: set = set()
        self._live_reasons: set = set()
        self._background: set = set()
        # reason id -> time before which it is not served again. Without it an exhausted budget or a
        # missing engine cost an event row, a WS packet and a ledger hold on every 30 second tick.
        self._retry_at: dict = {}
        # reason id -> last time "waiting for quota" was written, so it is not repeated every tick.
        self._quota_logged_at: dict = {}

    # Plumbing.

    def _open_store(self):
        store = self.deps.store()
        if store is not None:
            ensure(store)
        return store

    def _lock_token(self) -> str:
        return f'{self.host_id}:{secrets.token_hex(4)}'

    def _spend(self, store, key, purpose, now, reason_ref=None, units=1) -> tuple:
        spend = self.deps.budget or _budget_from_module(store)
        extra = {'reason_ref': reason_ref}
        if units != 1:
            extra['units'] = units
        try:
            answer = spend(key, purpose, now, **extra)
        except TypeError:
            # Simple budget callables only take the three positional values.
            answer = spend(key, purpose, now)
        except Exception as exc:  # noqa: BLE001 - a broken budget must never mean "unlimited"
            return False, f'budget_error: {type(exc).__name__}'
        if not isinstance(answer, (tuple, list)):
            return bool(answer), ''
        return bool(answer[0]), (str(answer[1]) if len(answer) > 1 else '')

    def _emit(self, events: Iterable[dict]) -> None:
        for event in events or []:
            try:
                pending = self.deps.publish(event)
                if asyncio.iscoroutine(pending):
                    self._spawn(pending)
            except Exception as exc:  # noqa: BLE001
                _warn('publish', exc)

    def _spawn(self, coro) -> None:
        try:
            task = self.deps.spawn(coro)
        except Exception:  # noqa: BLE001
            coro.close()
            return
        if isinstance(task, asyncio.Future):
            self._background.add(task)
            task.add_done_callback(self._background.discard)

    async def wait_idle(self, timeout: float = 30.0) -> None:
        deadline = time.time() + timeout
        while self._background:
            left = deadline - time.time()
            if left <= 0:
                break
            await asyncio.wait(list(self._background), timeout=max(0.01, left))

    def _mark_sources(self, refs: Iterable[str], status: str, note: str = '') -> list:
        """Write a review status onto each source's reaction (blocking). Returns the WS packets."""
        packets = []
        for ref in refs or []:
            try:
                packets.extend(self.deps.reactions.set_review_status(ref, status, note) or [])
            except Exception as exc:  # noqa: BLE001
                _warn('status', exc, ref)
        return packets

    async def _mark(self, refs: Iterable[str], status: str, note: str = '') -> None:
        packets = await asyncio.to_thread(self._mark_sources, list(refs or []), status, note)
        self._emit(packets)

    def _log_event(self, store, key, ctx, kind, reason='', payload=None, at=None) -> None:
        try:
            import agent_pulse as AP

            AP.record_event(
                store, key, ctx, kind, source='learn', reason=reason, payload=payload or {}, at=at
            )
        except Exception as exc:  # noqa: BLE001
            _warn('event', exc, kind)

    async def _ask_engine(self, key, ctx, purpose, system, prompt, ledger, call_id, turn_ref):
        """One text-only turn on the agent's own engine: (output, engine_started, error).
        The moment the engine really starts is written to the call ledger, once."""
        if self.deps.engine_for is None:
            return None, False, 'engine_unavailable'
        try:
            engine, model, run = self.deps.engine_for(key, ctx, purpose)
        except Exception as exc:  # noqa: BLE001
            return None, False, f'engine_unavailable: {type(exc).__name__}'
        marked: list = []

        async def note_start(*_args, **_kwargs):
            if marked:
                return
            marked.append(True)
            engine_name, model_name = str(engine or ''), str(model or '')
            await asyncio.to_thread(ledger.mark_engine, call_id, engine_name, model_name)

        request = dict(system=system, prompt=prompt, engine_started=note_start, tools=[])
        request.update(team_id=ctx, context_ref=ctx, turn_id=turn_ref, agent_key=key)
        request['purpose'] = purpose
        # Engines that report their own start call note_start themselves.
        if not getattr(run, 'marks_engine', False):
            await note_start()
        try:
            output = await asyncio.wait_for(run(request), timeout=REVIEW_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001
            return None, bool(marked), f'engine_error: {type(exc).__name__}'
        await note_start()
        if not isinstance(output, dict):
            output = {'text': str(output or '')}
        return output, True, None

    # Reaction review (4.4).

    def _load_sources(self, refs: Iterable[str]) -> list:
        found = []
        for ref in refs or []:
            try:
                source = self.deps.reactions.review_source(ref)
            except Exception:  # noqa: BLE001
                continue
            if source is not None:
                found.append(source)
        return found

    def review_prompt(self, store, key: str, ctx: str, sources: list) -> str:
        import reaction_values as RV

        where = 'nhóm ' + ctx[5:] if ctx.startswith('team:') else 'chat riêng với chủ'
        out = [f'Ngữ cảnh: {where}', 'Phản hồi cần xem xét (mỗi mục một mã nguồn):']
        out.extend(_source_line(src, RV) for src in sources)
        lessons = AL.prompt_block(store, key, ctx)
        if lessons:
            out.append('\n' + lessons)
        return '\n'.join(out)

    async def serve_reaction_review(self, reason: dict) -> dict:
        """Serve ONE `reaction_review` reason (4.4). The returned dict is read by tests and logs."""
        from agent_ledger import CallLedger, WakeReasons

        # The pulse loop calls this on the event loop: every store read and write goes to a thread.
        store = await asyncio.to_thread(self._open_store)
        if store is None:
            return {'outcome': 'no_store'}
        reason_id = int(reason['id'])
        if self._retry_at.get(reason_id, 0.0) > float(self.deps.clock()):
            return {'outcome': 'backoff'}
        reasons = WakeReasons(store)
        current = await asyncio.to_thread(reasons.get, reason_id)
        if current is None or current['status'] != 'pending':
            return {'outcome': 'gone'}
        if current['code'] != 'reaction_review':
            return {'outcome': 'gone'}
        key, ctx = current['agent_key'], current['context_ref']
        now = float(self.deps.clock())
        token = self._lock_token()
        if not await asyncio.to_thread(self.deps.try_busy, key, token):
            return {'outcome': 'busy'}
        try:
            refused = await self._admit(store, reasons, reason_id, key, ctx, now)
            if refused is not None:
                return refused
            claim = await asyncio.to_thread(
                reasons.claim, reason_id, purpose='reaction_review', obligation=False, now=now
            )
            if claim['outcome'] != 'claimed':
                if claim['outcome'] == 'quota':
                    note = _say(
                        'Đã chạm trần lượt chung của máy chủ',
                        'The server-wide turn ceiling is reached',
                    )
                    await self._mark_reason_waiting(reasons, reason_id, note)
                return {'outcome': claim['outcome']}
            self._live_reasons.add(reason_id)
            try:
                ledger = CallLedger(store)
                return await self._review_claimed(store, reasons, ledger, current, claim, now)
            finally:
                self._live_reasons.discard(reason_id)
        finally:
            # Release the busy lock from a worker thread; a second cancel still waits for it.
            from io_offload import run_io_quiet

            await run_io_quiet(self._unlocker(key, token))

    def _unlocker(self, key: str, token: str) -> Callable[[], None]:
        done: list = []

        def unlock() -> None:
            if done:
                return
            done.append(True)
            try:
                self.deps.release_busy(key, token)
            except Exception:  # noqa: BLE001
                pass

        return unlock

    def _quota_note_due(self, reason_id: int, now: float) -> bool:
        last = self._quota_logged_at.get(reason_id)
        if last is not None and now - last < QUOTA_RETRY_S:
            return False
        self._quota_logged_at[reason_id] = now
        return True

    async def _mark_reason_waiting(self, reasons, reason_id: int, note: str) -> None:
        live = await asyncio.to_thread(reasons.sources, reason_id, True)
        await self._mark([row['source_ref'] for row in live], 'waiting_quota', note)

    async def _admit(self, store, reasons, reason_id, key, ctx, now) -> Optional[dict]:
        """Budget gates in front of a claim. Returns the refusal, or None to go ahead."""
        quota_details = {'reason_id': reason_id, 'purpose': 'reaction_review'}
        # A private chat needs two free turns at this priority, one for the review and one for judging
        # the new message, so an ask_back/revise is never lost after its reactions were consumed.
        units = 2 if str(ctx).startswith('dm:') else 1
        ok, why = await asyncio.to_thread(
            self._spend, store, key, 'reaction_review', now, f'wr:{reason_id}', units
        )
        if not ok:
            # Checked every tick (the owner may raise the cap any time), but the status, the event and
            # the WS packet are written at most once per QUOTA_RETRY_S for each reason.
            if not self._quota_note_due(reason_id, now):
                return {'outcome': 'quota', 'reason': why, 'deduped': True}
            note = _say(
                'Hết hạn mức lượt hôm nay của trợ lý', "The assistant's daily turns are used up"
            )
            await self._mark_reason_waiting(reasons, reason_id, note)
            code = why or 'agent_daily_calls'
            await asyncio.to_thread(
                self._log_event, store, key, ctx, 'quota', code, quota_details, now
            )
            return {'outcome': 'quota', 'reason': why}
        if not str(ctx).startswith('team:'):
            return None
        if await asyncio.to_thread(self._team_judge_room, store, ctx, now):
            return None
        # The team's judge cap for today is spent (the team-side twin of units=2 above). Do not claim,
        # do not call the model; the reactions stay as they are until the next day opens.
        self._retry_at[reason_id] = _next_day(now)
        if self._quota_note_due(reason_id, now):
            note = _say(
                'Đã chạm trần phán xử hôm nay của nhóm',
                "The team's judge limit for today is reached",
            )
            await self._mark_reason_waiting(reasons, reason_id, note)
            await asyncio.to_thread(
                self._log_event, store, key, ctx, 'quota', 'judge_cap', quota_details, now
            )
        return {'outcome': 'quota', 'reason': 'judge_cap'}

    def _team_judge_room(self, store, ctx: str, now: float) -> bool:
        """Whether the team's `judge_daily` cap still has room today for judging a new message.

        Counted the way `Judge._reserve` counts: the team's `judge_batch` rows with an empty agent_key
        that were not refunded. None means unlimited. If the settings cannot be read the answer is
        yes, since the judge enforces its own cap anyway."""
        try:
            settings = dict(self.deps.judge_payload(ctx) or {})
        except Exception:  # noqa: BLE001
            return True
        cap = settings.get('judge_daily', 40)
        if cap is None:
            return True
        import agent_budget

        since = agent_budget.day_start(now)
        with closing(store._conn()) as conn:
            used = int(conn.execute(_TEAM_JUDGE_CALLS_SQL, (ctx, since)).fetchone()[0])
        return used < int(cap)

    async def _review_claimed(self, store, reasons, ledger, reason, claim, now) -> dict:
        reason_id = int(reason['id'])
        key, ctx = reason['agent_key'], reason['context_ref']
        refs, call_id = list(claim['sources']), int(claim['call_id'])
        turn_ref = f'wr:{reason_id}'
        await self._mark(refs, 'reviewing', '')
        sources = await asyncio.to_thread(self._load_sources, refs)
        try:
            prompt = await asyncio.to_thread(self.review_prompt, store, key, ctx, sources)
            system = (self.deps.persona(key) or '') + _REACTION_REVIEW_RULES
        except Exception as exc:  # noqa: BLE001
            await asyncio.to_thread(reasons.settle, reason_id, 'refunded', now=now)
            await self._mark(refs, 'pending_review', '')
            return {'outcome': 'error', 'error': f'prompt: {type(exc).__name__}'}
        output, started, failure = await self._ask_engine(
            key, ctx, 'reaction_review', system, prompt, ledger, call_id, turn_ref
        )
        trace = {'reason_id': reason_id, 'call_id': call_id}
        if failure:
            if not started:
                # The engine never came up: the turn is refunded and the reason rests for a while.
                self._retry_at[reason_id] = now + ENGINE_RETRY_S
            settle_as = 'error' if started else 'refunded'
            state = await asyncio.to_thread(reasons.settle, reason_id, settle_as, now=now)
            note = _say('Lượt xem xét lỗi, sẽ thử lại', 'The review failed and will be retried')
            await self._mark(refs, 'pending_review', note if started else '')
            await self._log_failure(store, key, ctx, failure, dict(trace, reason_status=state), now)
            return {'outcome': 'engine_error', 'error': failure, 'reason_status': state}
        verdict, problem = parse_review(output.get('text'), refs)
        if verdict is None:
            state = await asyncio.to_thread(
                reasons.settle, reason_id, 'error', now=now, **_tokens(output)
            )
            note = _say(
                'Lượt xem xét trả sai khuôn, sẽ thử lại',
                'The review returned an invalid format and will be retried',
            )
            await self._mark(refs, 'pending_review', note)
            await self._log_failure(store, key, ctx, problem, dict(trace, reason_status=state), now)
            return {'outcome': 'invalid', 'error': problem, 'reason_status': state}
        consumed = verdict['consumed']
        settled = await asyncio.to_thread(
            reasons.settle, reason_id, 'ok', consumed, now=now, **_tokens(output)
        )
        untouched = [ref for ref in refs if ref not in consumed]
        if untouched:
            await self._mark(untouched, 'pending_review', '')
        try:
            effect = await self._apply_review(
                store, key, ctx, reason_id, call_id, verdict, sources, now
            )
        except Exception as exc:  # noqa: BLE001
            effect = {
                'status': 'no_change',
                'status_reason': _say(
                    'Không áp dụng được kết quả xem xét', 'The review result could not be applied'
                ),
                'error': f'{type(exc).__name__}: {exc}',
            }
        requeued = await self._requeue_if_capped(reasons, reason_id, consumed, effect, now)
        await self._mark(consumed, effect['status'], effect.get('status_reason', ''))
        record = dict(trace, outcome=verdict['outcome'], consumed=consumed)
        record.update(moved_to=settled.get('moved_to'), status=effect['status'])
        record['reason'] = verdict['reason']
        if requeued:
            record['requeued_to'] = int(requeued)
        for name in _EFFECT_DETAILS:
            if effect.get(name) is not None:
                record[name] = effect[name]
        await asyncio.to_thread(
            self._log_event, store, key, ctx, 'reaction_review', verdict['outcome'], record, now
        )
        return dict(record, outcome='served', review=verdict['outcome'])

    async def _log_failure(self, store, key, ctx, code, details, now) -> None:
        await asyncio.to_thread(
            self._log_event, store, key, ctx, 'reaction_review_error', code, details, now
        )

    async def _requeue_if_capped(self, reasons, reason_id, consumed, effect, now):
        """The new message could not be judged because a limit was hit: hand the sources back to a
        waiting reason (nothing is consumed) and decide when to look again. Returns the new reason id."""
        if not effect.get('requeue'):
            return None
        requeued = await asyncio.to_thread(reasons.requeue, reason_id, consumed, now=now)
        # The team judge cap and the server ceiling only reopen tomorrow, so rerunning the review (one
        # model call) every 10 minutes would just hit them again. The agent's own budget: 10 minutes.
        if effect.get('silence') in ('judge_cap', 'server_ceiling'):
            wake_at = _next_day(now)
        else:
            wake_at = now + QUOTA_RETRY_S
        self._retry_at[reason_id] = wake_at
        if requeued:
            self._retry_at[int(requeued)] = wake_at
        return requeued

    async def _apply_review(
        self, store, key, ctx, reason_id, call_id, verdict, sources, now
    ) -> dict:
        outcome = verdict['outcome']
        if outcome == 'keep':
            return {'status': 'no_change', 'status_reason': verdict['reason'][:160]}
        if outcome == 'lesson':
            lesson = verdict['lesson']
            refs = [*verdict['consumed'], f'wr:{reason_id}', f'call:{call_id}']
            lesson_id = await asyncio.to_thread(
                AL.add,
                store,
                agent_key=key,
                scope=ctx,
                kind=lesson['kind'],
                text=lesson['text'],
                source='review',
                source_refs=refs,
                at=now,
            )
            note = _say('Đã rút bài học: ', 'Lesson recorded: ') + lesson['text'][:140]
            return {'status': 'adjusted', 'lesson_id': lesson_id, 'status_reason': note}
        return await self._judge_and_send(key, ctx, reason_id, verdict, sources)

    async def _judge_and_send(self, key, ctx, reason_id, verdict, sources) -> dict:
        outcome, draft = verdict['outcome'], verdict['message']
        by_ref = {src['source_ref']: src for src in sources}
        first = next((by_ref[ref] for ref in verdict['consumed'] if ref in by_ref), None)
        reply_to = first['message_id'] if first else None
        # Private chat: the new message joins the session that holds the message the owner reacted
        # to, not the report session.
        session_id = str(first.get('session_id') or '') if first and ctx.startswith('dm:') else ''
        review = dict(reason_id=reason_id, consumed=list(verdict['consumed']), context_ref=ctx)
        review.update(agent_key=key, outcome=outcome, reply_to=reply_to, session_id=session_id)
        payload = dict(await asyncio.to_thread(self.deps.judge_payload, ctx) or {})
        payload['origin'] = 'reaction_review'
        payload['draft'] = draft
        payload['review'] = review
        decision = await self.deps.judge.proactive(
            agent_key=key,
            context_ref=ctx,
            draft=draft,
            source_event=f'wr:{reason_id}',
            origin='reaction_review',
            payload=payload,
        )
        said, decision_id = decision.get('verdict'), decision.get('decision_id')
        silence = str(decision.get('silence_code') or '')
        if said != 'speak' and silence in CAP_SILENCE_CODES:
            # The judge stopped on a limit without judging. That is not "chose silence", and the
            # reaction must not be lost: the caller hands the sources back to a waiting reason.
            note = _say(
                'Hết hạn mức lượt hôm nay của trợ lý, sẽ xem lại sau',
                "The assistant's daily turns are used up; it will review again later",
            )
            waiting = dict(
                status='waiting_quota', requeue=True, verdict=said, decision_id=decision_id
            )
            return dict(waiting, silence=silence, status_reason=note)
        if said != 'speak':
            if said == 'wait':
                note = _say('Phán xử chọn chờ', 'The judge chose to wait')
            else:
                note = _say('Phán xử chọn im', 'The judge chose silence')
            return dict(
                status='no_change', status_reason=note, verdict=said, decision_id=decision_id
            )
        sent = await asyncio.to_thread(
            self._deliver, key, ctx, draft, outcome, reply_to, reason_id, decision_id, session_id
        )
        if not sent or sent.get('message_id') is None:
            note = _say('Chưa gửi được tin mới', 'The new message could not be sent')
            return dict(
                status='no_change', verdict='speak', decision_id=decision_id, status_reason=note
            )
        if outcome == 'ask_back':
            note = _say('Đã gửi câu hỏi lại', 'Sent a follow-up question')
        else:
            note = _say('Đã gửi bản sửa', 'Sent a revised answer')
        done = dict(status='adjusted', verdict='speak', decision_id=decision_id)
        return dict(done, message_id=sent['message_id'], status_reason=note)

    def _deliver(self, key, ctx, text, outcome, reply_to, reason_id, decision_id, session_id=''):
        if self.deps.send is None:
            return None
        meta = {'source_ref': f'wr:{reason_id}', 'decision_id': decision_id, 'reply_to': reply_to}
        meta['review'] = outcome
        meta['session_id'] = session_id or ''
        try:
            return self.deps.send(key, ctx, text, meta)
        except Exception as exc:  # noqa: BLE001
            _warn('send', exc)
            return None

    async def on_judge_send(self, decision: dict, payload: dict, mode: str) -> None:
        """Sender registered with part J (`agent_judge.register_sender`). An ask_back/revise that the
        judge told to WAIT has been released and re-judged as `speak`; only messages created by a
        reaction review (their `origin`) are handled here."""
        payload = payload or {}
        if str(payload.get('origin') or '') != 'reaction_review' or mode != 'send':
            return
        review = payload.get('review') or {}
        key = str(review.get('agent_key') or '')
        ctx = str(review.get('context_ref') or '')
        if not key or not ctx:
            return
        decision_id = (decision or {}).get('decision_id')
        draft = str(payload.get('draft') or '')
        session_id = str(review.get('session_id') or '')
        sent = await asyncio.to_thread(
            self._deliver,
            key,
            ctx,
            draft,
            review.get('outcome'),
            review.get('reply_to'),
            review.get('reason_id'),
            decision_id,
            session_id,
        )
        if not sent or sent.get('message_id') is None:
            return
        note = _say('Đã gửi tin mới sau khi chờ', 'Sent the new message after waiting')
        await self._mark(list(review.get('consumed') or []), 'adjusted', note)
        store = await asyncio.to_thread(self._open_store)
        if store is None:
            return
        details = {'reason_id': review.get('reason_id'), 'message_id': sent['message_id']}
        details['decision_id'] = decision_id
        label = str(review.get('outcome') or '')
        await asyncio.to_thread(
            self._log_event, store, key, ctx, 'reaction_review_sent', label, details
        )

    def recover_stale_claims(self, now: Optional[float] = None) -> list:
        """Settle `reaction_review` reasons stuck in `claimed` for longer than one turn (10 minutes
        plus 60 seconds) that this process is not serving: their old process died mid-turn. They
        settle as `interrupted`, so the sources go back to `pending` (or `failed` when out of
        attempts) instead of hanging forever. A ledger row past its engine mark still counts (T2
        reconciliation), one before it is refunded. Returns the freed reason ids; the WS packets for
        the new statuses are left in `self.stale_events` for the caller to publish on the loop."""
        from agent_ledger import WakeReasons

        self.stale_events = []
        store = self._open_store()
        if store is None:
            return []
        at = float(self.deps.clock()) if now is None else float(now)
        cutoff = at - REVIEW_TIMEOUT_S - 60.0
        with closing(store._conn()) as conn:
            stuck = [int(row[0]) for row in conn.execute(_STUCK_CLAIMS_SQL, (cutoff,)).fetchall()]
        reasons = WakeReasons(store)
        freed = []
        for reason_id in stuck:
            if reason_id in self._live_reasons:
                continue
            settled = reasons.settle(reason_id, 'interrupted', now=at)
            if settled.get('status') not in ('pending', 'failed', 'superseded'):
                continue
            freed.append(reason_id)
            holder = settled.get('moved_to') or reason_id
            live = [row['source_ref'] for row in reasons.sources(holder, live_only=True)]
            self.stale_events.extend(self._mark_sources(live, 'pending_review', ''))
        return freed

    def pending_reviews(self, limit: int = 20) -> list:
        """Waiting `reaction_review` reasons, oldest first; for a pulse host without a reason registry."""
        store = self._open_store()
        if store is None:
            return []
        with closing(store._conn()) as conn:
            return [
                dict(row) for row in conn.execute(_PENDING_REVIEWS_SQL, (int(limit),)).fetchall()
            ]

    # Self-review (8.3).

    def _review_state(self, store, key) -> dict:
        ensure(store)
        with closing(store._conn()) as conn:
            row = conn.execute(
                'SELECT * FROM agent_review_state WHERE agent_key = ?', (key,)
            ).fetchone()
        if row is None:
            return {'agent_key': key, 'last_review_at': None, 'last_attempt_at': None}
        return dict(row)

    def _stamp_attempt(self, store, key, now, ok: bool) -> None:
        """Record an attempt; only a successful one moves `last_review_at`."""
        with store._Tx(store) as conn:
            conn.execute(_UPSERT_STATE_SQL, (key, now if ok else None, now, now))

    def _unavailable_sources(self, store, key) -> set:
        """Sources self-review must not count: those a self-review or a reaction review already
        consumed, and those still attached to an unfinished reaction review (that turn will learn
        from them, and one reaction is learned from only once)."""
        taken: set = set()
        with closing(store._conn()) as conn:
            for sql in (_SELF_CONSUMED_SQL, _REACTION_CONSUMED_SQL, _REACTION_OPEN_SQL):
                taken.update(row[0] for row in conn.execute(sql, (key,)))
        return taken

    def evidence(self, store, key: str, now: float) -> dict:
        """FRESH evidence for self-review: speak/silent labels and useful signals newer than both
        `resumed_at` and the previous review, minus anything consumed or still under a reaction
        review, and minus labels that came from a reaction's speak/silent axis (those belong to the
        reaction review, not to a second round of learning)."""
        import agent_pulse as AP

        state = self._review_state(store, key)
        last_review = float(state.get('last_review_at') or 0.0)
        since = max(float(store.resumed_at(key) or 0.0), last_review)
        taken = self._unavailable_sources(store, key)
        labels = []
        for row in self.deps.judge.labeled(key, since):
            from_reaction = str(row.get('label_source') or '') == 'reaction'
            if f"decision:{row['id']}" not in taken and not from_reaction:
                labels.append(row)
        signals = []
        for sig in AP.signals(store, key, status='live'):
            if sig.get('kind') == 'context_init' or float(sig.get('at') or 0) <= since:
                continue
            if sig['source_ref'] not in taken:
                signals.append(sig)
        return {
            'since': since,
            'labels': labels[-MAX_EVIDENCE_ROWS:],
            'signals': signals[-MAX_EVIDENCE_ROWS:],
            'state': state,
            'n_labels': len(labels),
            'n_signals': len(signals),
        }

    def due(self, store, key: str, now: float) -> tuple:
        """(due?, why, evidence). Not due while the agent is off, within 24 hours of the last review,
        within the retry pause after a failed attempt, or without enough fresh evidence."""
        agent = store.agent_any(key)
        if not agent or agent.get('status') != 'active' or not agent.get('enabled'):
            return False, 'off', None
        state = self._review_state(store, key)
        if _within(state.get('last_review_at'), now, SELF_REVIEW_INTERVAL_S):
            return False, 'not_due', None
        if _within(state.get('last_attempt_at'), now, SELF_RETRY_AFTER_S):
            return False, 'backoff', None
        found = self.evidence(store, key, now)
        if found['n_labels'] >= MIN_NEW_LABELS or found['n_signals'] >= MIN_NEW_SIGNALS:
            return True, 'due', found
        return False, 'not_enough', found

    def self_prompt(self, store, key: str, ev: dict, contexts: list) -> tuple:
        """(prompt, evidence shown {code: context}, lessons shown {id: row})."""
        shown: dict[str, str] = {}
        profile = self.deps.judge.profile(key)
        out = ['Ngữ cảnh của bạn: ' + ', '.join(contexts or ['(chưa có)'])]
        out.append(f"Độ hăng hái hiện tại: {profile.get('eagerness') or '?'}")
        offsets = profile.get('offsets') or {}
        if offsets:
            pairs = ', '.join(f'{ref}={float(value):+.2f}' for ref, value in offsets.items())
            out.append('Độ lệch ngưỡng theo ngữ cảnh: ' + pairs)
        if ev['labels']:
            out.append('\nQuyết định nói/chờ/im có nhãn của chủ:')
        for row in ev['labels']:
            code = f"decision:{row['id']}"
            shown[code] = row['context_ref']
            quote = row.get('excerpt') or ''
            tail = f'kết luận {row["verdict"]} · nhãn {row["label"]} · "{quote}"'
            out.append(f'- [{code}] {row["context_ref"]} · {tail}')
        if ev['signals']:
            out.append('\nTín hiệu hữu ích:')
        for sig in ev['signals']:
            shown[sig['source_ref']] = sig['context_ref']
            emoji = f" {sig['emoji']}" if sig.get('emoji') else ''
            why = sig.get('reasons') or _load_json(sig.get('reasons_json'), [])
            line = f'- [{sig["source_ref"]}] {sig["context_ref"]} · {sig["kind"]}{emoji}'
            line += f' · giá trị {float(sig["value"]):+.2f}'
            if why:
                line += ' · lý do ' + ', '.join(why)
            out.append(line)
        active = AL.lessons(store, key, status='active', limit=60)
        known = {int(row['id']): row for row in active}
        if active:
            out.append('\nBài học đang dùng:')
            out.extend(AL.lesson_line(row) for row in active)
        return '\n'.join(out), shown, known

    def _recently_reverted(self, store, key, sig, now) -> bool:
        with closing(store._conn()) as conn:
            hit = conn.execute(_REVERTED_LATELY_SQL, (key, sig, now - REVERT_MEMORY_S)).fetchone()
        return hit is not None

    def _record_change(
        self,
        store,
        review_ref,
        key,
        ctx,
        kind,
        sig,
        evidence,
        why,
        status,
        reason='',
        before=None,
        after=None,
        now=None,
    ) -> int:
        head = (review_ref, key, ctx or '*', kind, sig)
        blobs = (
            _dump_json(before or {}),
            _dump_json(after or {}),
            _dump_json(list(evidence or [])),
        )
        tail = (str(why or '')[:300], status, str(reason or '')[:120], float(now))
        with store._Tx(store) as conn:
            return int(conn.execute(_INSERT_CHANGE_SQL, head + blobs + tail).lastrowid)

    def _patch_change(self, store, change_id, **columns) -> None:
        assignments = ', '.join(f'{name}=?' for name in columns)
        values = [_dump_json(v) if name.endswith('_json') else v for name, v in columns.items()]
        with store._Tx(store) as conn:
            conn.execute(
                f'UPDATE agent_review_changes SET {assignments} WHERE id=?',
                (*values, int(change_id)),
            )

    def _baseline_error_rate(self, key, ctx, now) -> float:
        recent = self.deps.judge.labeled(key, now - 30 * _DAY_S)
        window = [row for row in recent if _in_context(row, ctx) and row['label_at'] <= now]
        total, wrong = judge_errors(window)
        return wrong / total if total else 0.0

    def _open_observation(self, store, key, ctx, kind, change_id, before, after, now):
        """Observation window of 6.4 in part P. Reuse the row J already wrote through its hook (source
        `self_review:<id>`), otherwise write one. The baseline judge error rate goes on that row so the
        "+0.15 once there are 6 labels" rule has something to compare against."""
        import agent_pulse as AP

        tag = f'{SELF_SOURCE_PREFIX}{change_id}'
        existing = None
        for row in AP.policy_changes(store, key, 50):
            if row.get('source') == tag:
                existing = int(row['id'])
                break
        baseline = self._baseline_error_rate(key, ctx, now)
        if existing is None:
            spec = {'kind': kind, 'before': before, 'after': after, 'source': tag}
            spec['base_error_rate'] = baseline
            return AP.apply_policy_change(store, key, ctx, spec, at=now)
        with store._Tx(store) as conn:
            conn.execute(
                'UPDATE pulse_policy_changes SET base_error = ? WHERE id = ? AND base_error IS NULL',
                (baseline, existing),
            )
        return existing

    def _plan_change(self, store, key, change, plan, evidence, shown, known, contexts, now):
        """Validate one change from the closed list and fill `plan` with sig, before and after.
        `plan['ctx']` is updated as soon as the real context is known, because a refusal is recorded
        against it. Raises _ChangeRefused with a short code when the change may not apply."""
        kind, ctx = plan['kind'], plan['ctx']
        judge = self.deps.judge
        if kind == 'offset_set':
            if ctx not in contexts or ctx == '*':
                raise _ChangeRefused('context')
            target = max(-MAX_OFFSET, min(MAX_OFFSET, float(change.get('value'))))
            current = float((judge.profile(key).get('offsets') or {}).get(ctx, 0.0))
            if abs(target - current) < 0.005:
                raise _ChangeRefused('no_change')
            if judge.owner_held(key, kind, ctx):
                raise _ChangeRefused('owner_held')
            plan['sig'] = _signature(kind, ctx, 'up' if target > current else 'down')
            plan['before'] = {'offset': round(current, 4)}
            plan['after'] = {'offset': round(target, 4)}
        elif kind == 'eagerness_set':
            plan['ctx'] = ctx = '*'
            wanted = str(change.get('value') or '')
            if wanted not in EAGERNESS_LEVELS:
                raise _ChangeRefused('value')
            current = str(judge.profile(key).get('eagerness') or '')
            if current == wanted:
                raise _ChangeRefused('no_change')
            if judge.owner_held(key, kind, ctx):
                raise _ChangeRefused('owner_held')
            plan['sig'] = _signature(kind, ctx, wanted)
            plan['before'], plan['after'] = {'eagerness': current}, {'eagerness': wanted}
        elif kind == 'lesson_add':
            own_team = ctx.startswith('team:') and ctx in contexts
            if not own_team and ctx != f'dm:{key}':
                raise _ChangeRefused('context')
            if not any(str(shown.get(ref) or '') == ctx for ref in evidence):
                # A lesson for context X needs evidence from X itself, so wording the model drew from
                # team A or a private chat never lands in team B's prompt.
                raise _ChangeRefused('evidence_context')
            body = AL.clean_text(change.get('text'))
            lesson_kind = str(change.get('lesson_kind') or 'method')
            if not body or lesson_kind not in AL.KINDS:
                raise _ChangeRefused('value')
            plan['sig'] = _signature(kind, ctx, AL.normalize(body))
            plan['before'] = {}
            plan['after'] = {'text': body, 'kind': lesson_kind, 'scope': ctx}
        else:
            try:
                lesson_id = int(change.get('lesson_id'))
            except (TypeError, ValueError):
                raise _ChangeRefused('lesson') from None
            row = known.get(lesson_id)
            if row is None or row['status'] != 'active':
                raise _ChangeRefused('lesson')
            if row['scope'] == '*' or row['source'] == 'owner':
                raise _ChangeRefused('lesson')
            plan['ctx'] = row['scope']
            plan['sig'] = _signature(kind, '*', str(lesson_id))
            plan['before'] = {'lesson_id': lesson_id, 'scope': row['scope'], 'text': row['text']}
            plan['after'] = {}
            if kind == 'lesson_promote':
                spread = set()
                for ref in evidence:
                    if str(shown.get(ref) or '') not in ('', '*'):
                        spread.add(shown[ref])
                if len(spread) < AL.PROMOTE_MIN_CONTEXTS:
                    raise _ChangeRefused('contexts')
                plan['after'] = {'scope': '*', 'contexts': sorted(spread)}
        if self._recently_reverted(store, key, plan['sig'], now):
            raise _ChangeRefused('reverted_recently')

    def _refuse_change(self, store, review_ref, key, plan, evidence, why, code, now) -> dict:
        kind, ctx = plan['kind'], plan['ctx']
        sig = _signature(kind, ctx, '?')
        change_id = self._record_change(
            store, review_ref, key, ctx, kind, sig, evidence, why, 'rejected', code, now=now
        )
        return {'status': 'rejected', 'reason': code, 'change_id': change_id}

    def apply_change(
        self,
        store,
        key: str,
        ch: dict,
        shown: dict,
        known: dict,
        contexts: list,
        review_ref: str,
        now: float,
    ) -> dict:
        """Check and apply ONE change from the closed list.
        Returns {status: applied|rejected|proposal, reason, change_id}."""
        kind = str(ch.get('kind') or '')
        why = str(ch.get('why') or '')
        evidence = ch.get('evidence')
        if kind not in SELF_CHANGE_KINDS:
            return {'status': 'proposal', 'reason': 'out_of_scope', 'kind': kind}
        plan = {'kind': kind, 'ctx': str(ch.get('context_ref') or '')}
        if not isinstance(evidence, list):
            return self._refuse_change(store, review_ref, key, plan, [], why, 'evidence', now)
        if not evidence or not all(isinstance(ref, str) and ref in shown for ref in evidence):
            return self._refuse_change(store, review_ref, key, plan, evidence, why, 'evidence', now)
        try:
            self._plan_change(store, key, ch, plan, evidence, shown, known, contexts, now)
        except _ChangeRefused as refusal:
            code = refusal.code
        except (TypeError, ValueError):
            code = 'value'
        else:
            return self._carry_out(store, key, plan, evidence, why, review_ref, now)
        return self._refuse_change(store, review_ref, key, plan, evidence, why, code, now)

    def _carry_out(self, store, key, plan, evidence, why, review_ref, now) -> dict:
        kind, ctx = plan['kind'], plan['ctx']
        before, after = plan['before'], plan['after']
        change_id = self._record_change(
            store,
            review_ref,
            key,
            ctx,
            kind,
            plan['sig'],
            evidence,
            why,
            'applying',
            before=before,
            after=after,
            now=now,
        )
        tag = f'{SELF_SOURCE_PREFIX}{change_id}'
        try:
            after = self._enact(
                store, key, kind, ctx, before, after, evidence, tag, review_ref, now
            )
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, _ChangeRefused):
                code = exc.code
            else:
                code = f'apply_error: {type(exc).__name__}'
            self._patch_change(store, change_id, status='rejected', reject_reason=code[:120])
            return {'status': 'rejected', 'reason': code, 'change_id': change_id}
        window = None
        try:
            window = self._open_observation(store, key, ctx, kind, change_id, before, after, now)
        except Exception as exc:  # noqa: BLE001
            _warn('policy link', exc)
        self._patch_change(
            store, change_id, status='applied', after_json=after, policy_change_id=window
        )
        result = {'status': 'applied', 'change_id': change_id, 'policy_change_id': window}
        result.update(kind=kind, before=before, after=after)
        return result

    def _enact(self, store, key, kind, ctx, before, after, evidence, tag, review_ref, now) -> dict:
        """Perform an approved change. Returns `after` as it really ended up."""
        judge = self.deps.judge
        if kind == 'offset_set':
            echoed = judge.set_offset(key, ctx, float(after['offset']), tag) or {}
            if echoed.get('after') is None:
                return after
            return {'offset': round(float(echoed['after']), 4)}
        if kind == 'eagerness_set':
            judge.set_eagerness(key, after['eagerness'], tag)
            return after
        refs = [*evidence, review_ref]
        if kind == 'lesson_add':
            new_id = AL.add(
                store,
                agent_key=key,
                scope=ctx,
                kind=after['kind'],
                text=after['text'],
                source='review',
                source_refs=refs,
                at=now,
            )
            return dict(after, lesson_id=new_id)
        if kind == 'lesson_remove':
            revoked = AL.revoke(store, before['lesson_id'], by='review', reason=review_ref, at=now)
            if revoked is None:
                raise _ChangeRefused('lesson')
            return after
        promoted = AL.promote(
            store,
            before['lesson_id'],
            by='review',
            evidence_contexts=after['contexts'],
            source_refs=refs,
            at=now,
        )
        return dict(after, lesson_id=promoted)

    def _file_proposal(self, store, key, review_ref, area, text, evidence, now) -> Optional[int]:
        body = AL.clean_text(text, 600)
        if not body:
            return None
        cited = [str(ref) for ref in (evidence or []) if isinstance(ref, str)][:10]
        topic = area if area in OWNER_PROPOSAL_AREAS else 'other'
        values = (key, review_ref, topic, body, _dump_json(cited), now)
        with store._Tx(store) as conn:
            return int(conn.execute(_INSERT_PROPOSAL_SQL, values).lastrowid)

    def _mark_consumed(self, store, key, refs, review_ref, now) -> None:
        with store._Tx(store) as conn:
            for ref in refs:
                conn.execute(
                    'INSERT OR IGNORE INTO agent_review_consumed '
                    '(agent_key, source_ref, review_ref, at) VALUES (?, ?, ?, ?)',
                    (key, ref, review_ref, now),
                )

    async def maybe_self_review(self, agent_key: str) -> dict:
        """Run a self-review for one agent if it is due (8.3). Returns {"outcome", ...}."""
        store = await asyncio.to_thread(self._open_store)
        if store is None:
            return {'outcome': 'no_store'}
        key = str(agent_key)
        if key in self._reviewing_agents:
            return {'outcome': 'running'}
        now = float(self.deps.clock())
        ready, why, found = await asyncio.to_thread(self.due, store, key, now)
        if not ready:
            return {'outcome': why}
        self._reviewing_agents.add(key)
        token = self._lock_token()
        try:
            if not await asyncio.to_thread(self.deps.try_busy, key, token):
                return {'outcome': 'busy'}
            try:
                return await self._self_review_locked(store, key, found, now)
            finally:
                try:
                    await asyncio.to_thread(self.deps.release_busy, key, token)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            self._reviewing_agents.discard(key)

    async def _self_review_locked(self, store, key, found, now) -> dict:
        from agent_ledger import CallLedger, ReasonBusy

        quota = {'purpose': 'review'}
        ok, why = await asyncio.to_thread(self._spend, store, key, 'review', now)
        if not ok:
            code = why or 'agent_daily_calls'
            await asyncio.to_thread(self._log_event, store, key, '*', 'quota', code, quota, now)
            return {'outcome': 'quota', 'reason': why}
        ledger = CallLedger(store)
        review_ref = f'selfreview:{key}:{int(now * 1000)}'
        try:
            call_id = await asyncio.to_thread(
                ledger.reserve,
                purpose='review',
                reason_ref=review_ref,
                agent_key=key,
                context_ref='*',
                obligation=False,
                now=now,
            )
        except ReasonBusy:
            return {'outcome': 'ledger_busy'}
        if call_id is None:
            await asyncio.to_thread(
                self._log_event, store, key, '*', 'quota', 'server_ceiling', quota, now
            )
            return {'outcome': 'quota', 'reason': 'server_ceiling'}
        return await self._self_review_run(store, key, found, ledger, call_id, review_ref, now)

    async def _self_review_failed(self, store, key, call_id, outcome, code, now) -> dict:
        await asyncio.to_thread(self._stamp_attempt, store, key, now, False)
        await asyncio.to_thread(
            self._log_event, store, key, '*', 'self_review_error', code, {'call_id': call_id}, now
        )
        return {'outcome': outcome, 'error': code}

    async def _self_review_run(self, store, key, found, ledger, call_id, review_ref, now) -> dict:
        own = await asyncio.to_thread(self.deps.contexts, key) or []
        contexts = [ref for ref in own if ref != '*']
        if f'dm:{key}' not in contexts:
            contexts.append(f'dm:{key}')
        prompt, shown, known = await asyncio.to_thread(
            self.self_prompt, store, key, found, contexts
        )
        system = (self.deps.persona(key) or '') + _SELF_REVIEW_RULES
        output, started, failure = await self._ask_engine(
            key, '*', 'review', system, prompt, ledger, call_id, review_ref
        )
        if failure:
            if started:
                await asyncio.to_thread(ledger.settle, call_id, 'error')
            else:
                await asyncio.to_thread(ledger.refund, call_id)
            return await self._self_review_failed(store, key, call_id, 'engine_error', failure, now)
        parsed, problem = parse_self_review(output.get('text'))
        used = (output.get('tokens_in'), output.get('tokens_out'))
        if parsed is None:
            await asyncio.to_thread(ledger.settle, call_id, 'error', *used)
            return await self._self_review_failed(store, key, call_id, 'invalid', problem, now)
        results, proposal_ids = [], []
        applied_count = 0
        for position, change in enumerate(parsed['changes']):
            if position >= MAX_CHANGES_PER_REVIEW:
                skipped = str(change.get('kind') or '')
                results.append({'status': 'rejected', 'reason': 'over_limit', 'kind': skipped})
                continue
            result = await asyncio.to_thread(
                self.apply_change, store, key, change, shown, known, contexts, review_ref, now
            )
            if result['status'] == 'proposal':
                idea = f"{result.get('kind')}: {change.get('why') or change.get('text') or ''}"
                filed = await asyncio.to_thread(
                    self._file_proposal,
                    store,
                    key,
                    review_ref,
                    'other',
                    idea,
                    change.get('evidence'),
                    now,
                )
                if filed:
                    proposal_ids.append(filed)
            applied_count += result['status'] == 'applied'
            results.append(result)
        for idea in parsed['proposals'][:5]:
            area = str(idea.get('area') or 'other')
            filed = await asyncio.to_thread(
                self._file_proposal,
                store,
                key,
                review_ref,
                area,
                idea.get('text'),
                idea.get('evidence'),
                now,
            )
            if filed:
                proposal_ids.append(filed)
        await asyncio.to_thread(ledger.settle, call_id, 'ok', *used)
        await asyncio.to_thread(self._mark_consumed, store, key, list(shown), review_ref, now)
        await asyncio.to_thread(self._stamp_attempt, store, key, now, True)
        record = {'call_id': call_id, 'review_ref': review_ref, 'applied': applied_count}
        record.update(results=results, proposals=proposal_ids)
        record['evidence'] = sorted(shown)[:MAX_EVIDENCE_ROWS]
        record['reason'] = parsed['reason']
        await asyncio.to_thread(
            self._log_event, store, key, '*', 'self_review', f'applied:{applied_count}', record, now
        )
        return dict(record, outcome='reviewed')

    # Rolling back (6.4).

    def revert_policy(self, ch: dict) -> None:
        """Reverter registered with P for the self-review change kinds. Only changes whose source is
        `self_review:<id>` are touched; owner or label changes are not. If the owner has since set
        that value again, the owner's setting stays."""
        tag = str((ch or {}).get('source') or '')
        if not tag.startswith(SELF_SOURCE_PREFIX):
            return
        store = self._open_store()
        if store is None:
            return
        try:
            change_id = int(tag[len(SELF_SOURCE_PREFIX) :])
        except ValueError:
            return
        with closing(store._conn()) as conn:
            row = conn.execute(
                'SELECT * FROM agent_review_changes WHERE id = ?', (change_id,)
            ).fetchone()
        if row is None or row['status'] not in ('applied', 'kept'):
            return
        now = float(self.deps.clock())
        try:
            note = self._undo(store, row, f'revert:{tag}', now)
        except Exception as exc:  # noqa: BLE001
            note = f'revert_error: {type(exc).__name__}'
        owner_asked = str((ch or {}).get('revert_by') or '') == 'owner'
        cause = note or ('owner' if owner_asked else 'policy_revert')
        self._patch_change(
            store, change_id, status='reverted', reverted_at=now, revert_reason=cause
        )

    def _undo(self, store, row, why: str, now: float) -> str:
        """Undo one applied change. Returns a note ('' when done, 'owner_held' when left alone)."""
        key, ctx, kind = row['agent_key'], row['context_ref'], row['kind']
        before = _load_json(row['before_json'], {})
        after = _load_json(row['after_json'], {})
        judge = self.deps.judge
        if kind in ('offset_set', 'eagerness_set') and judge.owner_held(key, kind, ctx):
            return 'owner_held'
        if kind == 'offset_set':
            # Take back only this change's own shift (after - before), faded the way offsets fade.
            # Whatever the owner's labels taught during the observation window stays.
            import agent_judge_store as AJS

            raw_shift = float(after.get('offset') or 0.0) - float(before.get('offset') or 0.0)
            shift = AJS.decay(raw_shift, float(row['created_at']), now)
            current = float((judge.profile(key).get('offsets') or {}).get(ctx, 0.0))
            judge.set_offset(key, ctx, AJS.clamp_offset(current - shift), why)
        elif kind == 'eagerness_set':
            if before.get('eagerness'):
                judge.set_eagerness(key, before['eagerness'], why)
        elif kind in ('lesson_add', 'lesson_promote'):
            if after.get('lesson_id'):
                AL.revoke(store, int(after['lesson_id']), by='auto', reason=why, at=now)
            if kind == 'lesson_promote':
                AL.restore(store, int(before['lesson_id']), by='auto', reason=why, at=now)
        elif kind == 'lesson_remove':
            AL.restore(store, int(before['lesson_id']), by='auto', reason=why, at=now)
        return ''

    def _watched_changes(self, store) -> tuple:
        """Applied or kept changes that have an observation window, and those windows by id."""
        with closing(store._conn()) as conn:
            rows = [dict(row) for row in conn.execute(_WATCHED_CHANGES_SQL).fetchall()]
            if not rows:
                return rows, {}
            ids = ','.join(str(int(row['policy_change_id'])) for row in rows)
            found = conn.execute(
                f'SELECT id, status, decided_reason FROM pulse_policy_changes WHERE id IN ({ids})'
            ).fetchall()
        return rows, {int(row['id']): dict(row) for row in found}

    def refresh_policy_labels(self, now: Optional[float] = None) -> int:
        """Before P closes an observation window: count labels and judge errors since each watched
        self-review change (`agent_pulse.record_policy_labels`), and copy kept/reverted back from P.
        Returns how many changes got fresh label counts."""
        import agent_pulse as AP

        store = self._open_store()
        if store is None:
            return 0
        at = float(self.deps.clock()) if now is None else float(now)
        with store._Tx(store) as conn:
            # A process that died between `applying` and `applied` may have applied the effect with no
            # 6.4 window. Do not hide it: `interrupted` shows under Lessons with before/after so the
            # owner can check and fix it by hand.
            conn.execute(_MARK_INTERRUPTED_SQL, (at - STUCK_APPLYING_S,))
        watched, windows = self._watched_changes(store)
        refreshed = 0
        for row in watched:
            window = windows.get(int(row['policy_change_id']))
            if window is None:
                continue
            if window['status'] == 'kept':
                if row['status'] != 'kept':
                    self._patch_change(store, row['id'], status='kept')
                continue
            if window['status'] == 'reverted':
                cause = window.get('decided_reason') or 'policy_revert'
                self._patch_change(
                    store, row['id'], status='reverted', reverted_at=at, revert_reason=cause
                )
                continue
            if window['status'] != 'observing':
                continue
            since = float(row['created_at'])
            ctx = row['context_ref']
            relevant = [
                d for d in self.deps.judge.labeled(row['agent_key'], since) if _in_context(d, ctx)
            ]
            labels, errors = judge_errors(relevant)
            AP.record_policy_labels(store, int(row['policy_change_id']), labels, errors)
            refreshed += 1
        return refreshed

    async def tick(self, agents: Optional[Iterable[str]] = None) -> dict:
        """One beat, run before `PulseHost.tick` every 30 seconds: refresh labels for the observation
        windows, recover stuck claims, then look for agents due a self-review (each agent checked at
        most once per 10 minutes) and start those as separate tasks."""
        store = await asyncio.to_thread(self._open_store)
        if store is None:
            return {'skipped': 'no_store'}
        try:
            await asyncio.to_thread(self.refresh_policy_labels)
        except Exception as exc:  # noqa: BLE001
            _warn('labels', exc)
        try:
            await asyncio.to_thread(self.recover_stale_claims)
            self._emit(self.stale_events)
        except Exception as exc:  # noqa: BLE001
            _warn('stale', exc)
        now = float(self.deps.clock())
        started = 0
        for key in list(agents or []):
            if key in self._reviewing_agents:
                continue
            if now - self._last_due_check.get(key, 0.0) < _DUE_CHECK_EVERY_S:
                continue
            self._last_due_check[key] = now
            try:
                ready = (await asyncio.to_thread(self.due, store, key, now))[0]
            except Exception as exc:  # noqa: BLE001
                _warn('due', exc, key)
                continue
            if ready:
                self._spawn(self.maybe_self_review(key))
                started += 1
        return {'spawned': started}

    # The "lessons" part of the pulse view.

    def view_part(self, store, agent_key: str) -> dict:
        import agent_budget as AB
        import agent_pulse as AP

        ensure(store)
        key = str(agent_key)
        by_scope: dict = {}
        for row in AL.lessons(store, key, status='active'):
            entry = {name: row[name] for name in _LESSON_VIEW_FIELDS}
            by_scope.setdefault(row['scope'], []).append(entry)
        # Private chats first, then teams, and lessons used everywhere last.
        ordered = sorted(
            by_scope, key=lambda scope: (scope == '*', not scope.startswith('dm:'), scope)
        )
        try:
            older_notes = list(self.deps.legacy(key) or [])
        except Exception:  # noqa: BLE001
            older_notes = []
        with closing(store._conn()) as conn:
            changes = [dict(row) for row in conn.execute(_RECENT_CHANGES_SQL, (key,)).fetchall()]
            proposals = [
                dict(row) for row in conn.execute(_RECENT_PROPOSALS_SQL, (key,)).fetchall()
            ]
        windows = {int(row['id']): row for row in AP.policy_changes(store, key, 100)}
        reviews = AP.events(store, key, kinds=('reaction_review', 'self_review'), limit=5)
        registered = store.agent_any(key) or {}
        return {
            'name': 'lessons',
            'agent_key': key,
            'slug': registered.get('slug') or '',
            'scopes': [{'scope': scope, 'lessons': by_scope[scope]} for scope in ordered],
            'legacy': older_notes,
            'changes': [_change_view(change, windows) for change in changes],
            'proposals': [_proposal_view(row) for row in proposals],
            'budget': AB.usage(store, key, float(self.deps.clock())),
            'reviews': [_review_view(event) for event in reviews],
        }


def open_proposals(store, agent_key: str, limit: int = 5) -> list:
    """Proposals still open for one assistant, newest first; M5 turns them into procedure drafts."""
    ensure(store)
    with closing(store._conn()) as conn:
        rows = conn.execute(_OPEN_PROPOSALS_SQL, (str(agent_key), int(limit)))
        return [{name: row[name] for name in ('id', 'area', 'text', 'created_at')} for row in rows]


# Module-level entry points (contract section 3).

_wired: dict = {'host': None, 'pulse': False}


def wire(host: Optional[ReviewHost]) -> Optional[ReviewHost]:
    """main.py installs the default learning host once at startup, then calls register_with_pulse()."""
    _wired['host'] = host
    return host


def default() -> Optional[ReviewHost]:
    return _wired['host']


def _require_host() -> ReviewHost:
    host = _wired['host']
    if host is None:
        raise RuntimeError('agent_review chưa được nối (main.py gọi agent_review.wire)')
    return host


async def serve_reaction_review(reason: dict) -> dict:
    return await _require_host().serve_reaction_review(reason)


async def maybe_self_review(agent_key: str) -> dict:
    return await _require_host().maybe_self_review(agent_key)


def pending_reviews(limit: int = 20) -> list:
    return _require_host().pending_reviews(limit)


def view(store, agent_key: str) -> dict:
    """The "lessons" part of `GET /agents/{slug}/pulse` (P's registry)."""
    return _require_host().view_part(store, agent_key)


@dataclass
class LearnRouteDeps:
    # dashboard brain name -> resolved root
    brain_key: Callable[[str], str]
    # (root, slug) -> the assistant file exists
    agent_exists: Callable[[str, str], bool]
    # (root, slug) -> active agent_key or None
    agent_key: Callable[[str, str], Optional[str]]
    # () -> GoalStore or None
    store: Callable[[], Any]


def register_routes(app, deps: LearnRouteDeps) -> None:
    """Owner-only routes of the learning part (main's auth and CSRF middleware run first). An action
    reports success only AFTER the store was written, answering 200 with the fresh "lessons" view.
    - `POST /agents/{slug}/lessons/{lesson_id}/revoke`: withdraw a lesson (history kept).
    - `POST /agents/{slug}/lessons/{lesson_id}/promote`: the owner lifts a team or private-chat
      lesson to everywhere.
    - `POST /agents/{slug}/budget` {daily_calls: number | "unlimited"}: the assistant's daily cap on
      self-started turns.
    Rolling back a self-review change uses P's route (`POST /agents/{slug}/pulse/revert` with
    `change_id`)."""
    from fastapi.responses import JSONResponse
    import localefmt
    import agent_budget as AB

    def refuse(status: int, vi: str, en: str):
        return JSONResponse({'ok': False, 'error': localefmt.chu(vi, en)}, status_code=status)

    async def read_body(request) -> dict:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return {}
        return body if isinstance(body, dict) else {}

    def locate(slug: str, brain: str):
        root = deps.brain_key(brain)
        if not deps.agent_exists(root, slug):
            return None, refuse(404, 'Không tìm thấy trợ lý', 'Assistant not found')
        key = deps.agent_key(root, slug)
        store = deps.store()
        if key and store is not None:
            return (key, store), None
        return None, refuse(
            409,
            'Trợ lý chưa có bài học hay hạn mức nào',
            'This assistant has no lessons or limits yet',
        )

    def lessons_view(store, key):
        host = default()
        return {'name': 'lessons'} if host is None else host.view_part(store, key)

    async def run_action(slug, brain, action):
        found, problem = await asyncio.to_thread(locate, slug, brain)
        if problem is not None:
            return problem
        key, store = found
        try:
            result = await asyncio.to_thread(action, store, key)
        except PermissionError:
            return refuse(403, 'Chỉ chủ mới đổi được mục này', 'Only the owner can change this')
        except ValueError as exc:
            return refuse(400, f'Yêu cầu không hợp lệ: {exc}', f'Invalid request: {exc}')
        if result is None:
            return refuse(
                409, 'Không còn gì để đổi (đã đổi trước đó)', 'Nothing to change (already done)'
            )
        fresh = await asyncio.to_thread(lessons_view, store, key)
        return {'ok': True, 'result': result, 'view': fresh}

    @app.post('/agents/{slug}/lessons/{lesson_id}/revoke')
    async def agent_lesson_revoke(slug: str, lesson_id: int, brain: str = 'brain'):
        def revoke(store, key):
            row = AL.revoke(store, int(lesson_id), by='owner', reason='owner', agent_key=key)
            if not row:
                return None
            return {'lesson_id': row['id'], 'status': row['status']}

        return await run_action(slug, brain, revoke)

    @app.post('/agents/{slug}/lessons/{lesson_id}/promote')
    async def agent_lesson_promote(slug: str, lesson_id: int, brain: str = 'brain'):
        def promote(store, key):
            new_id = AL.promote(store, int(lesson_id), by='owner', agent_key=key)
            return {'lesson_id': new_id}

        return await run_action(slug, brain, promote)

    @app.post('/agents/{slug}/budget')
    async def agent_budget_set(slug: str, request: Request, brain: str = 'brain'):
        body = await read_body(request)
        if 'daily_calls' not in body:
            return refuse(400, 'Thiếu hạn mức', 'Missing limit')

        def set_cap(store, key):
            return {'daily_calls': AB.set_cap(store, key, body.get('daily_calls'), by='owner')}

        return await run_action(slug, brain, set_cap)


def register_with_pulse() -> bool:
    """Plug into P's registry, once: the `reaction_review` reason handler, the "lessons" view part,
    and the reverter for each self-review change kind. Without P's modules nothing happens (False)."""
    if _wired['pulse']:
        return True
    try:
        import agent_pulse as AP
        import agent_pulse_host as PH
    except ImportError:
        return False

    async def handle_reason(_host, reason):
        return await serve_reaction_review(reason)

    def lessons_part(store, key):
        return view(store, key)

    def revert(change):
        return _require_host().revert_policy(change)

    PH.register_reason_handler('reaction_review', handle_reason)
    PH.register_view_part('lessons', lessons_part)
    for kind in SELF_CHANGE_KINDS:
        AP.register_policy_reverter(kind, revert)
    _wired['pulse'] = True
    return True
