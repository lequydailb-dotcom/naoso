"""Which notices ring: Naota Core acting as the owner's notification commander.

Spec: naota-core-chi-huy-thong-bao, sections 3 to 6.

A notice in the bell belongs to a GROUP (its topic) and has a LEVEL (info, important, urgent).
Every group has a MODE naming the lowest level that still rings: all, important, urgent or off.
Out of the box the owner hears urgent notices only; the others still land in the bell, already
read and marked `filtered`. Naota Core's judge adjusts modes and per-kind rules from the owner's
emoji reactions (the Resonance set, `reaction_values.REACTION_EMOJI`) and quiets a notice that
keeps repeating. Core never silences an urgent notice; only the owner can, with mode "off" or by
pressing "Not needed" on that kind.

`decide` is the single place where (group, level, title) becomes loud, quiet or drop. main.py
calls it from `_notify_owner` and `_bo_vao_hom_thu` and does the delivery itself; this module
only holds the rules and their history, in `STATE_DIR/notify_policy.json`, behind one lock.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import uuid
from typing import Any, List, Optional

from config import STATE_DIR

STORE = STATE_DIR / 'notify_policy.json'
_STORE_LOCK = threading.RLock()

GROUPS = (
    'job',
    'reminder',
    'question',
    'agent',
    'suggest',
    'team',
    'incident',
    'connection',
    'chatbot',
    'cost',
    'update',
    'answer',
    'other',
)
LEVELS = ('info', 'important', 'urgent')
RANK = {level: rank for rank, level in enumerate(LEVELS)}
MODES = ('all', 'important', 'urgent', 'off')
# Lowest level rank each mode lets ring ("off" is handled apart).
THRESHOLD = {'all': 0, 'important': 1, 'urgent': 2}
DEFAULT_MODE = 'urgent'  # by default only urgent notices ring
# Groups whose default is not DEFAULT_MODE:
#   - suggest: the owner said (2026-11-14) that what an assistant finds by itself under Auto is a
#     suggestion or a reminder, not a notification. Its reminders join "reminder" (urgent); its
#     suggestions ring from "important" up, the way a message from a person would.
#   - answer: the push of a dashboard chat answer (push_policy.py). It keeps ringing for
#     everything as before; the owner can lower or switch it off here, and Core mutes it when the
#     owner keeps ignoring it.
#   - update: a Store update is an "info" notice and under the "urgent" default used to be filed
#     away unread, so nobody saw it. It rings for everything, and only once per new version
#     (pack_updates).
GROUP_DEFAULT_MODE = {'suggest': 'important', 'answer': 'all', 'update': 'all'}

# Display names (Vietnamese, English) for the chat tool and Core's messages; the dashboard uses
# its own i18n keys.
GROUP_NAMES = {
    'job': ('Kết quả việc', 'Job results'),
    'reminder': ('Nhắc lịch', 'Reminders'),
    'question': ('Câu hỏi chờ bạn', 'Questions for you'),
    'agent': ('Trợ lý chủ động', 'Assistants reaching out'),
    'suggest': ('Gợi ý của trợ lý', 'Assistant suggestions'),
    'team': ('Nhóm làm việc', 'Teams'),
    'incident': ('Sự cố', 'Incidents'),
    'connection': ('Kết nối và đăng nhập', 'Connections and sign-in'),
    'chatbot': ('Chatbot và khách', 'Chatbot and customers'),
    'cost': ('Chi phí', 'Costs'),
    'update': ('Cập nhật', 'Updates'),
    'answer': ('Câu trả lời chat', 'Chat answers'),
    'other': ('Khác', 'Other'),
}
MODE_NAMES = {
    'all': ('Tất cả', 'Everything'),
    'important': ('Đáng chú ý trở lên', 'Important and up'),
    'urgent': ('Chỉ tin khẩn', 'Urgent only'),
    'off': ('Tắt', 'Off'),
}


def _sources_by_group(table: dict) -> dict:
    return {source: group for group, sources in table.items() for source in sources}


# The group a notice falls in from its `source`, when the producer gives no group.
SOURCE_GROUP = _sources_by_group(
    {
        'reminder': ('reminder', 'mytask'),
        'job': ('job', 'webhook', 'github', 'goal', 'loop'),
        'connection': ('watch', 'engine', 'connections', 'zalo'),
        'agent': ('pulse', 'resonance'),
        'team': ('team',),
        'incident': ('incident',),
        'chatbot': ('chatbot', 'reply-policy', 'zalo-group'),
        'cost': ('cost',),
        'update': ('store',),
    }
)

REPEAT_N = 3  # one kind may ring this many times...
REPEAT_WINDOW_S = 6 * 3600  # ...per window; after that it is filtered (urgent ones never are)
SCORE_WINDOW_S = 30 * 86400
GROUP_STEP = 4  # feedback score that moves a group's mode by one step
FEEDBACK_KEEP = 500
CHANGES_KEEP = 100
LOUD_KEEP = 20
_LOUD_KINDS_MAX = 1000  # kinds tracked for the repeat rule before the stalest half is dropped

# Points per reaction (Resonance emoji) and per axis button ("Nên báo" / "Không cần báo").
EMOJI_SCORE = {'like': 1, 'love': 1, 'wow': 1, 'haha': 0, 'sad': -1, 'angry': -1}
AXES = {'needed': 2, 'not_needed': -2}


def _now() -> float:
    return time.time()


def _empty_state() -> dict:
    return {
        'version': 1,
        'groups': {},
        'signatures': {},
        'feedback': [],
        'loud': {},
        'changes': [],
        'dropped': {},
    }


def _read_state() -> dict:
    """The stored policy, repaired: any section missing or of the wrong type starts empty."""
    try:
        stored = json.loads(STORE.read_text(encoding='utf-8'))
    except OSError:
        return _empty_state()
    except ValueError as exc:
        print(f'[notify policy] broken {STORE.name}: {exc}', file=sys.stderr)
        return _empty_state()
    if not isinstance(stored, dict):
        return _empty_state()
    for section, empty in _empty_state().items():
        if not isinstance(stored.get(section), type(empty)):
            stored[section] = empty
    return stored


def _write_state(state: dict) -> None:
    try:
        STORE.parent.mkdir(parents=True, exist_ok=True)
        staging = STORE.with_suffix('.json.tmp')
        staging.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding='utf-8')
        staging.replace(STORE)
    except OSError as exc:
        print(f'[notify policy] cannot save: {exc}', file=sys.stderr)


def _speaks_vietnamese() -> bool:
    try:
        import localefmt

        return localefmt.chu('vi', 'en') == 'vi'
    except Exception:
        return True


def _localized(pair) -> str:
    vietnamese, english = pair
    return vietnamese if _speaks_vietnamese() else english


def group_name(g: str) -> str:
    return _localized(GROUP_NAMES.get(g, GROUP_NAMES['other']))


def mode_name(m: str) -> str:
    return _localized(MODE_NAMES.get(m, MODE_NAMES[DEFAULT_MODE]))


# ---- Classifying a notice --------------------------------------------------------------------
def group_of(
    source: str = '', kind: str = '', viec: Optional[dict] = None, dedup: str = '', group: str = ''
) -> str:
    """Group of a notice: a valid explicit `group` first, then "question" for a job waiting on the
    owner, then whatever its source maps to."""
    explicit = str(group or '').strip()
    if explicit in GROUPS:
        return explicit
    job = viec if isinstance(viec, dict) else {}
    if str(job.get('status') or '') == 'hoi' or str(dedup or '').startswith('ask:'):
        return 'question'
    origin = str(source or '').strip()
    if origin in SOURCE_GROUP:
        return SOURCE_GROUP[origin]
    if job.get('kind') == 'task' or str(kind or '') in ('answer', 'report'):
        return 'job'
    return 'other'


def level_of(level: str = '', quiet: bool = False, group: str = '') -> str:
    """Level of a notice: a valid explicit `level` first. Reminders and questions are urgent (the
    owner set them up, or someone is waiting on them), quiet notices are info, the rest important."""
    explicit = str(level or '').strip()
    if explicit in LEVELS:
        return explicit
    if group in ('reminder', 'question'):
        return 'urgent'
    if quiet:
        return 'info'
    return 'important'


# Applied in this order: links, long hex ids, numbers, then anything that is not a word character.
_SIGNATURE_STEPS = (
    (re.compile(r'https?://\S+'), ' '),
    (re.compile(r'\b[0-9a-f]{6,}\b'), '#'),
    (re.compile(r'\d+'), '#'),
    (re.compile(r"[^\w#' ]+"), ' '),
)


def signature(title: str) -> str:
    """Which notices count as "the same kind": the title with numbers, ids, times and links
    removed. "Job 'X' failed, try 3" and "try 4" match; two different jobs, whose quoted names
    differ, do not."""
    text = str(title or '').lower()
    for pattern, stand_in in _SIGNATURE_STEPS:
        text = pattern.sub(stand_in, text)
    return ' '.join(text.split())[:100]


def _kind_key(group: str, sig: str) -> str:
    return f'{group}|{sig}'


def default_mode(group: str) -> str:
    return GROUP_DEFAULT_MODE.get(group, DEFAULT_MODE)


def mode_of(group: str, d: Optional[dict] = None) -> dict:
    state = _read_state() if d is None else d
    entry = state['groups'].get(group) or {}
    chosen = entry.get('mode')
    return {
        'mode': chosen if chosen in MODES else default_mode(group),
        'set_by': entry.get('set_by') or 'default',
        'since': float(entry.get('since') or 0),
    }


# ---- The decision ------------------------------------------------------------------------------
def _below_mode(level: str, mode: str) -> bool:
    """Is `level` under what `mode` lets ring? An "off" set by Core still lets urgent through."""
    floor = 2 if mode == 'off' else THRESHOLD.get(mode, 2)
    return RANK[level] < floor


def _trim_loud(loud: dict) -> None:
    if len(loud) <= _LOUD_KINDS_MAX:
        return
    stalest = sorted(loud, key=lambda kind: max(loud[kind] or [0]))[:500]
    for kind in stalest:
        loud.pop(kind, None)


def decide(
    group: str, level: str, title: str, now: Optional[float] = None, record: bool = True
) -> dict:
    """Judge one notice: {"group", "level", "sig", "verdict", "why"}, verdict loud, quiet or drop.

    `why` is "off" (the owner switched the group off; dropped), "mode" (below the group's mode),
    "muted" or "always" (a rule for this kind), "repeat" (this kind already rang REPEAT_N times
    within REPEAT_WINDOW_S) or "" (loud for its level). With `record`, a loud verdict is timed for
    the repeat rule.
    """
    moment = _now() if now is None else float(now)
    group = group if group in GROUPS else 'other'
    level = level if level in LEVELS else 'important'
    sig = signature(title)
    key = _kind_key(group, sig)
    verdict = {'group': group, 'level': level, 'sig': sig, 'verdict': 'loud', 'why': ''}

    def settle(result, why):
        verdict.update(verdict=result, why=why)
        return verdict

    with _STORE_LOCK:
        state = _read_state()
        mode = mode_of(group, state)
        rule = state['signatures'].get(key) or {}
        if mode['mode'] == 'off' and mode['set_by'] != 'core':
            state['dropped'][group] = int(state['dropped'].get(group) or 0) + 1
            _write_state(state)
            return settle('drop', 'off')
        owner_muted = rule.get('set_by') == 'owner'
        if rule.get('rule') == 'mute' and (level != 'urgent' or owner_muted):
            return settle('quiet', 'muted')
        if rule.get('rule') == 'always':
            verdict['why'] = 'always'
        elif _below_mode(level, mode['mode']):
            return settle('quiet', 'mode')
        recent = [
            stamp
            for stamp in (state['loud'].get(key) or [])
            if moment - float(stamp) < REPEAT_WINDOW_S
        ]
        if level != 'urgent' and len(recent) >= REPEAT_N:
            return settle('quiet', 'repeat')
        if record:
            state['loud'][key] = (recent + [moment])[-LOUD_KEEP:]
            _trim_loud(state['loud'])
            _write_state(state)
    return verdict


# ---- Changes, by the owner or by Core ---------------------------------------------------------
def _log_change(
    state: dict,
    kind: str,
    target: str,
    before: Any,
    after: Any,
    reason: str,
    set_by: str,
    label: str = '',
) -> dict:
    entry = {
        'id': uuid.uuid4().hex[:10],
        'ts': _now(),
        'kind': kind,
        'target': target,
        'from': before,
        'to': after,
        'reason': str(reason or '')[:300],
        'set_by': set_by,
        'label': str(label or '')[:120],
        'undone': False,
    }
    state['changes'] = (state['changes'] + [entry])[-CHANGES_KEEP:]
    return entry


def set_mode(group: str, mode: str, set_by: str = 'owner', reason: str = '') -> Optional[dict]:
    """Change a group's mode. Returns the logged change, or None when the input is invalid or
    nothing would change."""
    if group not in GROUPS or mode not in MODES:
        return None
    with _STORE_LOCK:
        state = _read_state()
        current = mode_of(group, state)
        if (current['mode'], current['set_by']) == (mode, set_by):
            return None
        state['groups'][group] = {'mode': mode, 'set_by': set_by, 'since': _now()}
        change = _log_change(
            state, 'group', group, current['mode'], mode, reason, set_by, group_name(group)
        )
        _write_state(state)
        return change


def set_rule(
    group: str,
    sig: str,
    rule: Optional[str],
    set_by: str = 'owner',
    label: str = '',
    reason: str = '',
) -> Optional[dict]:
    """Rule for one kind of notice: "mute" (filtered), "always" (rings unless the owner switched
    the group off) or None (rule removed)."""
    if group not in GROUPS or not sig or rule not in ('mute', 'always', None):
        return None
    with _STORE_LOCK:
        state = _read_state()
        key = _kind_key(group, sig)
        current = (state['signatures'].get(key) or {}).get('rule')
        if current == rule:
            return None
        if rule is None:
            state['signatures'].pop(key, None)
        else:
            state['signatures'][key] = {
                'rule': rule,
                'set_by': set_by,
                'label': str(label or sig)[:120],
                'at': _now(),
            }
        change = _log_change(state, 'kind', key, current, rule, reason, set_by, label or sig)
        _write_state(state)
        return change


def undo(change_id: str) -> Optional[dict]:
    """Restore what one change replaced. Returns that change, now marked undone, or None."""
    with _STORE_LOCK:
        state = _read_state()
        change = next(
            (c for c in state['changes'] if c.get('id') == change_id and not c.get('undone')),
            None,
        )
        if change is None:
            return None
        target, previous = change['target'], change['from']
        if change['kind'] == 'group':
            restored = previous if previous in MODES else default_mode(target)
            state['groups'][target] = {'mode': restored, 'set_by': 'owner', 'since': _now()}
        elif previous in ('mute', 'always'):
            existing = state['signatures'].get(target) or {}
            state['signatures'][target] = {
                'rule': previous,
                'set_by': 'owner',
                'label': existing.get('label') or change.get('label'),
                'at': _now(),
            }
        else:
            state['signatures'].pop(target, None)
        change['undone'] = True
        _write_state(state)
        return change


# ---- Core's judge: learning from the owner's reactions ------------------------------------------
def score_of(value: str = '', axis: str = '') -> int:
    emoji_points = int(EMOJI_SCORE.get(str(value or ''), 0))
    return emoji_points + int(AXES.get(str(axis or ''), 0))


def _points(entry: dict) -> int:
    return int(entry.get('score') or 0)


def _kind_reaction(item, group, sig, label, axis, filtered, vietnamese) -> Optional[dict]:
    """The per-kind rule an axis button asks for, applied; None when there is none."""
    if axis == 'not_needed':
        # The owner said so, so even an urgent kind gets muted (as the owner, which Core cannot).
        return set_rule(
            group,
            sig,
            'mute',
            set_by='owner' if item.get('level') == 'urgent' else 'core',
            label=label,
            reason='Bạn bấm Không cần báo.' if vietnamese else 'You pressed Not needed.',
        )
    if axis == 'needed' and filtered:
        return set_rule(
            group,
            sig,
            'always',
            set_by='core',
            label=label,
            reason=(
                'Bạn bấm Nên báo lên một tin đã lọc.'
                if vietnamese
                else 'You pressed Needed on a filtered notice.'
            ),
        )
    return None


def react(item: dict, value: str = '', axis: str = '') -> List[dict]:
    """Record the owner's reaction to one bell item and let Core adjust. Returns Core's changes.

    - "Not needed" (`not_needed`) mutes that kind, an urgent one included, since the owner asked.
    - "Needed" (`needed`) on a filtered item makes that kind always ring.
    - The group's score since its last change, over at most 30 days: -GROUP_STEP or lower moves
      its mode one step quieter; +GROUP_STEP or more from filtered items moves it one step louder.
    """
    group = str(item.get('group') or '') or group_of(
        source=item.get('source') or '', kind=item.get('kind') or ''
    )
    if group not in GROUPS:
        group = 'other'
    sig = str(item.get('sig') or signature(item.get('title') or ''))
    filtered = bool(item.get('filtered'))
    label = str(item.get('title') or sig)[:120]
    feedback = {
        'ts': _now(),
        'group': group,
        'sig': sig,
        'score': score_of(value, axis),
        'filtered': filtered,
        'value': str(value or ''),
        'axis': str(axis or ''),
    }
    with _STORE_LOCK:
        state = _read_state()
        state['feedback'] = (state['feedback'] + [feedback])[-FEEDBACK_KEEP:]
        _write_state(state)

    vietnamese = _speaks_vietnamese()
    changes: List[dict] = []
    rule_change = _kind_reaction(item, group, sig, label, axis, filtered, vietnamese)
    if rule_change:
        changes.append(rule_change)

    with _STORE_LOCK:
        state = _read_state()
        mode = mode_of(group, state)
        window_start = max(mode['since'], _now() - SCORE_WINDOW_S)
        counted = [
            entry
            for entry in state['feedback']
            if entry.get('group') == group and float(entry.get('ts') or 0) >= window_start
        ]
        total = sum(_points(entry) for entry in counted)
        praise = sum(
            _points(entry) for entry in counted if entry.get('filtered') and _points(entry) > 0
        )

    step = MODES.index(mode['mode'])
    mode_change = None
    if total <= -GROUP_STEP and step < len(MODES) - 1:
        mode_change = set_mode(
            group,
            MODES[step + 1],
            set_by='core',
            reason=(
                f'Điểm phản hồi của nhóm là {total} (nhiều tin bạn thấy không cần).'
                if vietnamese
                else f"The group's feedback score is {total} (many notices you found unneeded)."
            ),
        )
    elif praise >= GROUP_STEP and step > 0:
        mode_change = set_mode(
            group,
            MODES[step - 1],
            set_by='core',
            reason=(
                f'Bạn đánh giá tốt {praise} điểm trên các tin đã lọc của nhóm.'
                if vietnamese
                else f"You rated the group's filtered notices {praise} points up."
            ),
        )
    if mode_change:
        changes.append(mode_change)
    return changes


def _describe_kind(label: str, after, vietnamese: bool) -> str:
    if after == 'mute':
        if vietnamese:
            return f'Em sẽ lọc các tin kiểu "{label}".'
        return f'I will filter notices like "{label}".'
    if after == 'always':
        if vietnamese:
            return f'Em sẽ luôn báo các tin kiểu "{label}".'
        return f'I will always ring for notices like "{label}".'
    if vietnamese:
        return f'Em bỏ luật riêng cho các tin kiểu "{label}".'
    return f'I removed the rule for notices like "{label}".'


def describe(c: dict, hint: bool = True) -> str:
    """One sentence about a change, for Core's chat and the chat tool; `hint` adds where to undo
    it."""
    vietnamese = _speaks_vietnamese()
    if c.get('kind') == 'group':
        name = group_name(str(c.get('target')))
        before, after = mode_name(c.get('from')), mode_name(c.get('to'))
        if vietnamese:
            sentence = f'Em vừa chuyển nhóm {name} từ {before} sang {after}.'
        else:
            sentence = f'I moved the group {name} from {before} to {after}.'
    else:
        sentence = _describe_kind(str(c.get('label') or ''), c.get('to'), vietnamese)
    if c.get('reason'):
        sentence += ' ' + str(c['reason'])
    if hint:
        sentence += (
            ' Hoàn tác ở Bộ lọc thông báo của chuông.'
            if vietnamese
            else " Undo it in the bell's notification filter."
        )
    return sentence


def status(changes: int = 20) -> dict:
    """Every group's mode, the per-kind rules, recent changes and drop counts (dashboard and chat
    tool)."""
    with _STORE_LOCK:
        state = _read_state()
    groups = [
        {
            'group': g,
            'name': group_name(g),
            **mode_of(g, state),
            'dropped': int(state['dropped'].get(g) or 0),
        }
        for g in GROUPS
    ]
    rules = []
    for key, rule in state['signatures'].items():
        owner_group, _, sig = key.partition('|')
        rules.append({'key': key, 'group': owner_group, 'sig': sig, **rule})
    rules.sort(key=lambda r: -float(r.get('at') or 0))
    newest_first = list(reversed(state['changes']))[: max(1, int(changes))]
    recent = [dict(c, text=describe(c, hint=False)) for c in newest_first]
    return {
        'groups': groups,
        'rules': rules,
        'changes': recent,
        'default': DEFAULT_MODE,
        'modes': list(MODES),
    }


def find_rules(query: str) -> List[dict]:
    """Per-kind rules whose signature or label contains `query` (chat tool, op=unmute)."""
    wanted = signature(query)
    if not wanted:
        return []
    return [
        r
        for r in status(0)['rules']
        if wanted in r.get('sig', '') or wanted in signature(r.get('label') or '')
    ]
