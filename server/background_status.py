"""Background work of one chat, and catching promises nothing will keep.

The incident behind this module: Naota answered "I am digging through the code to see whether the
bot group filters messages, I will tell you as soon as I know" and then never spoke again. No report
came back, and the user had no way to see whether anything was actually running.

Two of the three causes are handled here:

1. **Empty promises.** A turn ends the moment the model stops writing, and nothing wakes it later
   to "tell you as soon as I know". Banning such phrasing in the prompt is an endless word chase,
   so this module checks the facts instead: did the turn leave any background work behind? If the
   answer promises a report and nothing is queued, Naota says so right under the answer rather
   than letting the user wait for a report that will never come.

2. **Invisible work.** Real background work did not show anywhere in the chat. `active_view()`
   collects what will report back to this chat (Kanban tasks, loops, reminders, tracked shell
   processes) so the dashboard can draw a live status strip.

3. Elsewhere: Kanban orchestration is OFF by default, so work queued from chat just sits there
   (see `tasks.TaskRunner._dispatch` and the `naota-task` plugin).

This module never blocks or edits the model's answer. It only adds facts next to it.
"""

from __future__ import annotations

import re
import time
import unicodedata

import lang as lang_mod
import lang_registry
import lexicon  # promise patterns, one set per language
import localefmt

# Kanban states that still lead to a run and a report. Mirrors task_store.ACTIVE_STATUS; copied
# so this module does not have to import the whole task layer.
ACTIVE_TASK_STATUS = ('triage', 'todo', 'ready', 'running', 'review', 'blocked')

# Accepted but not yet picked up by anyone.
QUEUED_TASK_STATUS = ('triage', 'todo', 'ready')

# The strip is something to glance at, not the Tasks page, so it lists only this many items.
MAX_ITEMS = 12

# Queued work stuck behind disabled orchestration is news only while it is new. An old backlog
# that keeps the strip lit forever teaches people to ignore it, and then a real failure goes unread.
STALLED_FRESH_SEC = 86_400  # one day

# Sort rank of each status in the strip (lower shows first).
_STATUS_RANK = {
    name: rank
    for rank, name in enumerate(
        ('running', 'review', 'blocked', 'ready', 'todo', 'triage', 'enabled', 'pending')
    )
}

_TITLE_MAX = 160


def _norm(value: str) -> str:
    """Lowercase, accent-free, single-spaced text, so ASCII patterns match real Vietnamese.

    NFKD leaves "đ" (U+0111) whole, so it is mapped by hand first; without it every pattern
    containing "dang", "do" or "doi" would silently never match.
    """
    text = str(value or '')
    for accented, plain in (('đ', 'd'), ('Đ', 'D')):
        text = text.replace(accented, plain)
    decomposed = unicodedata.normalize('NFKD', text.casefold())
    bare = ''.join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ' '.join(bare.split())


# Code and verbatim snippets are not the model's own words, so they are blanked before matching.
_CODE_FENCE = re.compile(r'```.*?```', re.S)
_INLINE_CODE = re.compile(r'`[^`\n]*`')

# The promise patterns themselves live in server/lexicon/<code>.py (the PROMISE set of each
# language). They are kept narrow on purpose: a false hit pastes a needless warning under a good
# answer, and people stop trusting that line.


def _promise_patterns(lang: str = '', sample: str = ''):
    """(name, regex) pairs for the language of the answer.

    Without a lexicon for that language, every known set is merged rather than returning nothing:
    this is a safety net, and an empty net would quietly switch off the "no report-back promises"
    rule of CLAUDE.md.
    """
    code = lang_registry.chuan_hoa(lang) or lang_mod.detect(sample or '')[0]
    chosen = lexicon.get(code)
    if chosen is not None:
        return chosen.PROMISE
    merged = []
    for other in lexicon.ma_list():
        module = lexicon.get(other)
        if module is None:
            continue
        merged.extend(module.PROMISE)
    return tuple(merged)


def detect_promise(text: str, lang: str = '') -> str:
    """Name of the "I will report back" pattern found in an answer, or '' when there is none."""
    # A name rather than a bool lets logs show which pattern fired, so tuning rests on data.
    original = str(text or '')
    if not original.strip():
        return ''
    without_code = _INLINE_CODE.sub(' ', _CODE_FENCE.sub(' ', original))
    haystack = _norm(without_code)
    for name, regex in _promise_patterns(lang, text):
        if regex.search(haystack):
            return name
    return ''


def promise_note(orchestration: str = '') -> str:
    """The factual line pasted under an answer that promised a report but queued nothing.

    Spoken prose in Naota's own voice, no table, no em dash. Short on purpose: an earlier
    three-paragraph version explaining how turns end was accurate but confusing mid-chat. The
    reader only needs to know whether a report will come and what to do now.
    """
    parts = [
        localefmt.chu(
            '⚠ Câu trả lời trên hẹn sẽ báo lại nhưng KHÔNG đặt việc nền nào, nên sẽ '
            'không có báo cáo nào tự về đây. Nhắn "làm luôn" để làm ngay, hoặc "giao '
            'việc nền" để đẩy vào hàng đợi và kết quả tự rơi về khung chat này.',
            '⚠ I said I would report back but queued NO background work, so no '
            'report will arrive here on its own. Reply "do it now" and I will do it '
            'right away, or "queue it" and I will queue it so the result lands in this '
            'chat by itself.',
        )
    ]
    if orchestration and orchestration != 'auto':
        parts.append(
            localefmt.chu(
                'Lưu ý thêm: việc nền của brain này chưa tự chạy, có giao thì cũng nằm '
                'chờ. Bật "AI tự vận hành" ở trang Nhiệm vụ nếu muốn nó chạy một mình.',
                'Also note: background work in this brain does not run on its own yet, '
                'so queued work just waits. Turn on "AI self-driving" on the Tasks page '
                'to let it run by itself.',
            )
        )
    return '\n\n'.join(parts)


def _belongs(record: dict, field: str, chat_id: str) -> bool:
    """True when `record[field]` names this chat (never true without a chat id)."""
    return bool(chat_id) and str(record.get(field) or '') == chat_id


def _entry(kind: str, ident: str, title, status: str, mine: bool, at: float) -> dict:
    return dict(
        kind=kind,
        id=ident,
        title=str(title)[:_TITLE_MAX],
        status=status,
        mine=mine,
        at=at,
    )


def _from_task(task: dict, chat_id: str) -> dict:
    ident = str(task.get('id') or '')
    stamp = task.get('updated_at') or task.get('created_at') or 0
    return _entry(
        'task',
        ident,
        task.get('title') or ident,
        str(task.get('status') or 'triage'),
        _belongs(task, 'chat_id', chat_id),
        float(stamp),
    )


def _from_loop(loop: dict, chat_id: str, active_slug: str) -> dict:
    slug = str(loop.get('slug') or '')
    is_running = bool(active_slug) and active_slug == slug
    return _entry(
        'loop',
        slug,
        loop.get('name') or slug,
        'running' if is_running else 'enabled',
        _belongs(loop, 'owner_chat', chat_id),
        0.0,
    )


def _from_reminder(reminder: dict, chat_id: str) -> dict:
    ident = str(reminder.get('id') or '')
    entry = _entry(
        'reminder',
        ident,
        reminder.get('label') or reminder.get('text') or ident,
        'pending',
        _belongs(reminder, 'chat_id', chat_id),
        float(reminder.get('due_at') or 0),
    )
    entry['due'] = str(reminder.get('due_human') or '')
    return entry


def _from_job(job: dict, chat_id: str) -> dict:
    """A shell process Naota is watching (tien_trinh_nen). Only live ones are passed in, and each
    reports back to its chat when it ends, so the status is always "running"."""
    fallback = localefmt.chu('tiến trình nền', 'background process')
    return _entry(
        'job',
        str(job.get('id') or ''),
        job.get('mo_ta') or fallback,
        'running',
        _belongs(job, 'chat_id', chat_id),
        float(job.get('bat_dau') or 0),
    )


def active_view(
    tasks: list,
    loops: list,
    reminders: list,
    chat_id: str = '',
    orchestration: str = 'off',
    running_loop: str = '',
    now: float = 0.0,
    voice_tasks: list = None,
    jobs: list = None,
) -> dict:
    """Summarise live background work for the status strip of one chat.

    Takes data already loaded by the caller (it reads no store itself), so tests need no server.

    `mine` marks work bound to this chat (`chat_id` / `owner_chat`). Work of other chats is still
    listed but counted apart: "the machine is busy" and "MY job is running" are different answers.

    `level` decides whether the strip shows at all. A first version opened every chat with
    "9 background jobs waiting" that were just reminders waiting for their hour, which the
    Recurring list already shows. Only two states deserve to interrupt a chat:

      - "run"   something is really running
      - "stall" freshly queued work that will not run because orchestration is off
      - "idle"  anything else; the strip stays hidden
    """
    chat = str(chat_id or '').strip()
    clock = float(now) or time.time()
    active_slug = str(running_loop or '')

    entries = [
        _from_task(t, chat) for t in tasks or [] if str(t.get('status') or '') in ACTIVE_TASK_STATUS
    ]
    entries += [_from_loop(lp, chat, active_slug) for lp in loops or [] if lp.get('enabled')]
    entries += [_from_reminder(r, chat) for r in reminders or []]
    entries += [_from_job(j, chat) for j in jobs or []]
    # `voice_tasks` (voice_brain._PENDING) adds no entries: each voice job already has its own
    # Kanban card, so listing it again would count one job twice. It only feeds `voice_count`.

    # This chat's work first, then by status rank, then by title.
    entries.sort(key=lambda e: (not e['mine'], _STATUS_RANK.get(e['status'], 9), e['title']))

    # Mark the queued tasks that will sit still because orchestration is off; the strip draws only
    # these, so the browser does not have to repeat the rule.
    orchestration_off = str(orchestration or 'off') != 'auto'
    for entry in entries:
        recent = not entry['at'] or clock - entry['at'] <= STALLED_FRESH_SEC
        entry['stalled'] = bool(
            orchestration_off
            and entry['kind'] == 'task'
            and entry['status'] in QUEUED_TASK_STATUS
            and recent
        )

    mine_count = sum(1 for e in entries if e['mine'])
    running_count = sum(1 for e in entries if e['status'] == 'running')
    stalled_count = sum(1 for e in entries if e['stalled'])
    if running_count:
        level = 'run'
    elif stalled_count:
        level = 'stall'
    else:
        level = 'idle'
    total = len(entries)
    view = {
        'count': total,
        'mine_count': mine_count,
        'running_count': running_count,
        'stalled_count': stalled_count,
        # Voice-brain jobs counted apart: the dashboard uses it to decide when to check in with
        # "still looking" during this very conversation.
        'voice_count': len(voice_tasks or []),
        'level': level,
        'orchestration': str(orchestration or 'off'),
        'items': entries[:MAX_ITEMS],
        'truncated': max(0, total - MAX_ITEMS),
    }
    return view


def has_pending_work(view: dict) -> bool:
    """Whether anything will speak back to this chat on its own.

    Decides if the empty-promise warning is needed. Queued tasks with orchestration off do not
    count: they will sit still, and that silence is exactly the complaint.
    """
    if not isinstance(view, dict):
        return False
    if view.get('running_count'):
        return True
    auto = str(view.get('orchestration') or 'off') == 'auto'
    if auto and view.get('count'):
        return True
    # Loops and reminders have their own scheduler and do not depend on Kanban orchestration.
    return any(item.get('kind') in ('loop', 'reminder') for item in view.get('items') or [])
