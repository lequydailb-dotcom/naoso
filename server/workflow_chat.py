"""The I/O-free half of chatting with a teammate (the Cộng sự page): agents and workflows.

What lives here, so main.py can stay thin and the tests need no engine:
1. `persona_cua_phien` reads a session's `channel` ("agent:<slug>" or "workflow:<slug>"). The turn
   dispatcher in main.py branches on it: an agent session swaps the system prompt, a workflow session
   runs `execute_workflow` instead of asking the main brain.
2. A workflow run behaves as one chat turn. `chay()` drains the run's event stream, forwards frames
   to the chat box (`status`) and to the right column (`wf_event`), and returns a summary from which
   main.py builds the reply with `tin_xong`, `tin_loi` or `tin_cho_duyet`.
3. `quyet_dinh_luot` decides whether a message is a RUN or a sentence ABOUT the workflow itself
   ("update the workflow...", "re-evaluate the 7-step process", "merge some steps"). The latter goes
   to the main brain, which can read and edit the workflow file, instead of becoming `{{input}}`.

The rule that matters most: a run never ends without a message in the chat. A stream that breaks off
(an engine dying before it can emit `error`) still ends as `trang_thai="error"` with a clear reason.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

import localefmt
import naota_core

# How much of the previous result is carried into a follow-up message.
PREVIOUS_RESULT_CAP = 8000
_PERSONA_KINDS = ('agent', 'workflow')


def persona_cua_phien(row: Optional[dict]) -> Optional[Tuple[str, str]]:
    """('agent' | 'workflow', slug) when the session belongs to a teammate, else None."""
    channel = str((row or {}).get('channel') or '')
    # Naota Core is no persona: its chat is a normal Naota turn plus a role block.
    if naota_core.is_core_channel(channel):
        return None
    kind, sep, slug = channel.partition(':')
    if sep and slug and kind in _PERSONA_KINDS:
        return kind, slug
    return None


def ghep_dau_vao(user_message: str, ket_qua_truoc: str) -> str:
    """Append the previous result, so a follow-up such as "fix paragraph 2" knows what it refers to."""
    message = str(user_message or '')
    previous = str(ket_qua_truoc or '')
    if previous:
        return message + '\n\n# Kết quả lần trước\n' + previous[:PREVIOUS_RESULT_CAP]
    return message


def tin_xong(so_lan: int, so_buoc: int, giay: int, ket_qua: str) -> str:
    """The reply of a finished run: a one-line receipt, then the result."""
    body = str(ket_qua or '').strip()
    if not body:
        body = localefmt.chu(
            '(quy trình xong nhưng không có nội dung)',
            '(the workflow finished but returned nothing)',
        )
    run, steps, seconds = int(so_lan), int(so_buoc), int(giay)
    return localefmt.chu(
        f'Lần chạy #{run} · {steps} bước · {seconds} giây\n\n{body}',
        f'Run #{run} · {steps} steps · {seconds} seconds\n\n{body}',
    )


def tin_loi(i: Optional[int], agent: str, loi: str) -> str:
    """The reply of a failed run, naming the step (1-based) and its agent when known."""
    reason = str(loi or '').strip() or localefmt.chu('không rõ lý do', 'reason unknown')
    if i is None:
        return localefmt.chu(
            f'Quy trình dừng vì lỗi: {reason}', f'The workflow stopped on an error: {reason}'
        )
    step = int(i) + 1
    who = f' ({agent})' if agent else ''
    return localefmt.chu(
        f'Quy trình dừng ở bước {step}{who}: {reason}',
        f'The workflow stopped at step {step}{who}: {reason}',
    )


def tin_cho_duyet(node: str, prompt: str) -> str:
    """The reply of a run paused for approval, with the question the step asks."""
    question = str(prompt or '').strip()
    parts = [
        localefmt.chu(
            f'Quy trình đang chờ duyệt bước "{node}"',
            f'The workflow is waiting for approval of step "{node}"',
        )
    ]
    if question:
        parts.append(': ' + question)
    parts.append(
        localefmt.chu(
            '. Bấm Duyệt ở cột phải để chạy tiếp.',
            '. Press Approve in the right column to continue.',
        )
    )
    return ''.join(parts)


def _step_status(index: int, total: int, agent: str) -> dict:
    return {
        'type': 'status',
        'content': localefmt.chu(
            f'Bước {index + 1}/{total}: {agent} đang làm...',
            f'Step {index + 1}/{total}: {agent} is working...',
        ),
    }


async def _close_stream(events) -> None:
    closer = getattr(events, 'aclose', None)
    if not closer:
        return
    try:
        await closer()
    except Exception:
        # The run is over either way; a stream that cannot close cleanly changes nothing.
        return


async def chay(events, emit: Callable[[dict], Awaitable[None]]) -> Dict[str, Any]:
    """Drain one run's event stream; `emit(frame)` sends a frame to the browser.

    Frames sent:
    - `status` whenever a step starts (the "working" chip of the chat box);
    - `wf_event` for EVERY event except `step_text` (the right column draws progress; step_text is far
      too frequent and the column shows no per-step text).
    No `stream` frames: main.py sends the whole reply once the result is in, so the live bubble and
    the stored message are identical.
    """
    outcome: Dict[str, Any] = {
        'trang_thai': 'error',
        'ket_qua': '',
        'so_buoc': 0,
        'loi': None,
        'wait': None,
        'run_id': '',
    }
    agents: Dict[int, str] = {}
    current: Optional[int] = None
    settled = False

    def agent_of(step: Optional[int]) -> str:
        return agents.get(-1 if step is None else step, '')

    try:
        async for ev in events:
            kind = ev.get('type')
            if kind == 'start':
                outcome['so_buoc'] = int(ev.get('steps') or 0)
                outcome['run_id'] = str(ev.get('run_id') or '')
            elif kind == 'step_start':
                current = int(ev.get('i') or 0)
                agents[current] = str(ev.get('agent') or '')
                total = outcome['so_buoc'] or current + 1
                await emit(_step_status(current, total, agents[current]))
            elif kind == 'done':
                outcome.update(trang_thai='done', ket_qua=str(ev.get('result') or ''))
                settled = True
            elif kind == 'error':
                # A step failure carries its own `i` and `agent` (main.py attaches them), so trust
                # those first; only an error outside any step (workflow not found, broken stream)
                # lacks `i` and falls back to the step that was running.
                failed = current if ev.get('i') is None else int(ev.get('i'))
                outcome['trang_thai'] = 'error'
                outcome['loi'] = {
                    'i': failed,
                    'agent': str(ev.get('agent') or agent_of(failed)),
                    'content': str(ev.get('content') or ''),
                }
                settled = True
            elif kind == 'wait_user':
                outcome.update(trang_thai='waiting', wait=dict(ev))
                settled = True
            if kind != 'step_text':
                await emit({'type': 'wf_event', 'event': dict(ev)})
    finally:
        await _close_stream(events)

    if not settled:
        outcome['trang_thai'] = 'error'
        outcome['loi'] = {
            'i': current,
            'agent': agent_of(current),
            'content': localefmt.chu(
                'luồng chạy không kết thúc (engine dừng mà không báo)',
                'the run never finished (the engine stopped without saying so)',
            ),
        }
    return outcome


# ============================================================
# A message ABOUT the workflow versus a message asking for a RUN
# ============================================================
# What happened: in a workflow:<slug> session every message became the `{{input}}` of a run. The owner
# wrote "update the workflow so it publishes even when the review fails" and "re-evaluate the current
# 7 steps and cut some", two sentences ABOUT the workflow, and the workflow went off to write an
# article from them: 7 steps, 640 seconds, plan quota burnt, a review of article.md nobody asked for.
#
# The two possible mistakes do not cost the same, which is why this guesses instead of asking back:
#   - taking a remark about the workflow for a run costs ten engine minutes, quota and a useless result;
#   - taking a real brief for a remark costs one cheap chat turn, whose answer says how to force a run.
# So the fence leans toward the CHEAP side and always says out loud that nothing ran.

# Forcing a run: a prefix at the start of the message. The Run button sends `wf_run` and needs none.
RUN_PREFIXES = ('chay:', 'run:')


def _fold(text: str) -> str:
    """Lowercase with Vietnamese accents removed, so each pattern is written once.

    Owners often type without accents ("quy trinh", "cap nhat"), above all on a phone; keeping an
    accented and an unaccented copy of every pattern would let the two drift apart."""
    decomposed = unicodedata.normalize('NFD', str(text or ''))
    bare = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    return bare.replace('đ', 'd').replace('Đ', 'D').lower()


def _one_of(*options: str) -> str:
    return '(?:' + '|'.join(options) + ')'


# Verbs of editing or reviewing. "chạy", "viết", "làm" are left out on purpose: they belong to a brief.
_REVIEW_VERBS = _one_of(
    'danh gia',
    'xem lai',
    'ra soat',
    'soat lai',
    'kiem lai',
    'cap nhat',
    'sua',
    'chinh',
    'doi',
    'viet lai',
    'thiet ke lai',
    'toi uu',
    'cai tien',
    'hoan thien',
    'rut gon',
    'gian luoc',
    'don gian hoa',
    'gop',
    'tach',
    'tom tat',
    'giai thich',
    'liet ke',
    'bo',
    'xoa',
    'them',
    'giam',
    'bot',
    'tang',
    'update',
    'edit',
    'change',
    'evaluate',
    'review',
    'simplify',
    'reduce',
    'merge',
    'summari[sz]e',
    'explain',
    'optimi[sz]e',
)
# Nouns that point AT the open workflow. A bare "quy trinh" does not count: "write a summary of the
# fish-sauce process (quy trình)" is a brief, and misreading it would cost the owner a run they wanted.
_SELF_NOUNS = _one_of(
    'workflow',
    'pipeline',
    'steps',
    'quy trinh ' + _one_of('nay', 'hien tai', 'tren', 'o day', 'dang mo', 'cua minh', 'cua toi'),
    'lai quy trinh',
    'chinh quy trinh',
    'so buoc',
    r'\d+ buoc',
    'cac buoc ' + _one_of('nay', 'hien tai'),
    'buoc nao',
)
# Verb and noun may come in either order ("update the workflow", "can this workflow be merged"), at
# most 40 characters apart and never across a sentence end: two separate clauses say nothing about
# each other.
_SAME_SENTENCE = r'[^.!?\n]{0,40}'
# A verb glued to "bước" ("drop the fact-check step", "add a photo QC step", "merge steps 2 and 3"):
# the clearest structural edit, which the two patterns above miss because the noun is a step's own
# name. Requiring them glued keeps "list the steps of a cake recipe" out.
_STEP_EDIT = (
    r'\b'
    + _one_of('bo', 'xoa', 'them', 'gop', 'tach', 'doi', 'bot', 'giam', 'chen')
    + r'\s+'
    + r'(?:mot\s+|1\s+)?'
    + r'buoc\b'
)
# An editing verb glued to "quy trình"/"workflow" that is NOT followed by a naming phrase ("update the
# workflow:", "fix the workflow please", "cut the workflow down to 4 steps"). What follows matters:
# "summarise the process OF MAKING FISH SAUCE" also glues verb to noun, yet names a different process,
# so it is a brief. The verbs are only the editing and reviewing kind; summarise, explain and list are
# the work of an article.
_EDIT_VERBS = _one_of(
    'cap nhat',
    'sua(?: lai)?',
    'chinh(?: lai)?',
    'doi',
    'thiet ke lai',
    'toi uu(?: lai)?',
    'cai tien',
    'hoan thien',
    'rut gon',
    'gian luoc',
    'don gian hoa',
    'gop',
    'tach',
    'danh gia(?: lai)?',
    'xem lai',
    'ra soat',
    'soat lai',
    'kiem lai',
    'update',
    'edit',
    'change',
    'simplify',
    'reduce',
    'refactor',
    'redesign',
    'optimi[sz]e',
)
_NOT_A_NAME = _one_of(
    '$',
    r'[,.:;!?)\n]',
    r'\s+'
    + _one_of(
        'nay',
        'hien tai',
        'tren',
        'do',
        'di',
        'lai',
        'voi',
        'thanh',
        'con',
        'xuong',
        'len',
        'sao',
        'giup',
        'cho',
        'nhu',
        'the',
        'duoc',
        'nhe',
    )
    + r'\b',
)
_WORKFLOW_EDIT = (
    _EDIT_VERBS + r'\s+(?:cai\s+|chinh\s+)?' + _one_of('quy trinh', 'workflow') + _NOT_A_NAME
)
_ABOUT_WORKFLOW = tuple(
    re.compile(pattern)
    for pattern in (
        _REVIEW_VERBS + r'\b' + _SAME_SENTENCE + r'\b' + _SELF_NOUNS,
        _SELF_NOUNS + r'\b' + _SAME_SENTENCE + r'\b' + _REVIEW_VERBS,
        _STEP_EDIT,
        _WORKFLOW_EDIT,
    )
)


def tach_lenh_chay(user_message: str) -> Tuple[bool, str]:
    """(run forced?, message without the prefix). "chạy:" is the way out when the fence guesses wrong."""
    text = str(user_message or '')
    trimmed = text.lstrip()
    folded = _fold(trimmed)
    prefix = next((p for p in RUN_PREFIXES if folded.startswith(p)), None)
    if prefix is None:
        return False, text
    return True, trimmed[len(prefix) :].lstrip()


def la_tin_ve_quy_trinh(user_message: str) -> bool:
    """True when the message talks ABOUT the workflow (edit, review, summarise it) rather than a brief."""
    folded = _fold(user_message)
    return bool(folded.strip()) and any(rule.search(folded) for rule in _ABOUT_WORKFLOW)


def quyet_dinh_luot(user_message: str, ep_chay: bool = False) -> Tuple[str, str]:
    """Route a message of a workflow:<slug> session: ('chay' | 'tra_loi', message without prefix).

    Pure and at module level so tests call it directly: it decides whether a message burns ten engine
    minutes, and a decision that cannot be tested cannot be trusted.
    """
    forced, text = tach_lenh_chay(user_message)
    if ep_chay or forced or not la_tin_ve_quy_trinh(text):
        return 'chay', text
    return 'tra_loi', text


def tin_khong_chay(ten: str = '') -> str:
    """Says plainly that no run started, and how to force one if the guess was wrong."""
    quoted = f' "{ten}"' if str(ten or '').strip() else ''
    vi = (
        f'Tin này đang nói về chính quy trình{quoted} nên được trả lời thay vì chạy. '
        'Muốn chạy thật với đúng câu này thì bấm nút Chạy ở cột phải, hoặc gửi lại với '
        '"chạy:" ở đầu tin.'
    )
    en = (
        f'This message is about the workflow{quoted} itself, so I answered instead of running it. '
        'To really run it with this exact message, press Run in the right column, or send it again '
        'starting with "chạy:".'
    )
    return localefmt.chu(vi, en)


def khoi_quy_trinh_dang_mo(
    ten: str, slug: str, duong_dan: str, so_buoc: int, buoc: Optional[list] = None
) -> str:
    """Context block for the main brain: which workflow's chat the owner is standing in.

    Same idea as the editor's "[FILE ĐANG MỞ...]" block (see CLAUDE.md): it names the file this turn is
    about, so "update the workflow" never has to guess which one. The step names are listed too: asking
    "can some steps be merged" should not cost every answer an extra round of reading the file.
    """
    lines = [
        f'[QUY TRÌNH ĐANG MỞ trong trang Cộng sự: {ten} (slug: {slug}, {int(so_buoc)} bước)',
        f'File quy trình: {duong_dan}',
    ]
    for number, step in enumerate(buoc or [], start=1):
        step = step or {}
        task = str(step.get('task') or '').strip().replace('\n', ' ')
        lines.append(f'  B{number}. {step.get("agent") or "?"}: {task[:120]}')
    lines.append(
        'Người dùng đang nói VỀ quy trình này, không phải đặt một đề bài cho nó. Đọc file trên trước '
        'khi trả lời; được yêu cầu sửa/gộp/thêm/bớt bước thì ghi thẳng vào chính file đó rồi nói '
        'đã đổi những gì. KHÔNG tự chạy quy trình.]'
    )
    return '\n'.join(lines)
