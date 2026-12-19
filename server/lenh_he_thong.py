"""Naota's own "/" system commands: the CORE that the web chat and Telegram share.

Why this module exists: the web chat used to know only three commands (/new /reset /stop) while
Telegram had a whole set of its own inside `main.py::_tg_command`. The two channels described the
same idea in two different ways, and every Claude Code style command (compact the context, plan
mode, show usage...) had to be written twice. What lives here does NOT depend on the channel: the
instruction block of `/plan`, the conversation compaction behind `/compact`, and the formatting of
numbers for text-only channels.

Principle: Naota handles these commands itself instead of borrowing the ones built into Claude
Code. The API engines, Codex, Grok and Antigravity have no `/compact` or `/plan` of Claude Code, so
leaning on those would make the abilities depend on the brain, against the rule "Naota's
capabilities do not change with the model".

The two instruction blocks (`/plan`, `/goal`) take the same form as `[SKILL: ...]`: a square
bracket block placed BEFORE the user's sentence and closed by ]\\n\\n. That way the chat bubble,
the conversation title and the "send again" button all see exactly what the user typed (see
dashboard/app.js::chuNguoiGo and sessions.py::title_from_message).
"""

import contextlib
import json
import re
import sys

import compaction
import localefmt

# Markers. They MUST match dashboard/chat-lenh.js letter for letter (a test pins both sides).
PLAN_MARK = '[CHẾ ĐỘ KẾ HOẠCH:'
GOAL_MARK = '[MỤC TIÊU:'
GOAL_TAG = 'NAOTA_GOAL'
# A hidden line inside the /goal block of an automatic round (v >= 2). The dashboard uses it to show
# that round as a collapsible "nudged to continue" line with a Stop goal button, even after a reload.
GOAL_ROUND_TAG = 'NAOTA_GOAL_ROUND'
GOAL_MAX_ROUNDS = 5
# How many owner messages typed during a /goal the block carries; the oldest are dropped first.
GOAL_MAX_ADDED = 5

# Anchored at the start of a LINE, not of the message: the dashboard puts the "pinned file" and the
# "interface context" blocks in front of this one, so it seldom sits at byte 0. Anchoring per line
# still keeps a pasted paragraph that happens to mention these words mid-sentence from counting.
_PLAN_LINE = re.compile(r'(?m)^\[CHẾ ĐỘ KẾ HOẠCH:')
_GOAL_STATUS = re.compile(r'<!--\s*' + GOAL_TAG + r':\s*([\s\S]*?)\s*-->')

# Fewer messages (user plus Naota) than this leaves nothing worth folding.
_MIN_MESSAGES_TO_COMPACT = 4
# The most recent messages kept word for word when compacting by summary (two question/answer rounds).
_KEEP_RECENT = 4
# API providers on which Naota's background compactor is known to work (the same list as the
# after-turn compaction hook in main.py). Others (Ollama, OpenAI-compatible) have an unproven summary
# path, so instead of guessing and compacting badly the reply says plainly it is not supported.
_COMPACTABLE_PROVIDERS = ('openrouter', 'openai', 'anthropic-api', 'gemini', 'groq', 'deepseek')
_STATUS_CHARS = 300


def khoi_ke_hoach() -> str:
    """The `/plan` instruction block: a turn that only READS and PROPOSES, with no outside action.

    These are instructions for the model, not something the user typed. On the three CLI engines
    that have a tool gate (Claude Code, Grok, Antigravity) the server also lowers the turn's
    permission to `suggest` (see `la_luot_ke_hoach`), so the gate really blocks instead of relying on
    the wording alone.
    """
    rules = (
        'Lượt này CHƯA được làm gì ra bên ngoài: không ghi hay xoá file, không gửi tin, không '
        'đăng bài, không tạo đơn, không chạy hay sửa quảng cáo, không xếp việc nền, không đặt '
        'lịch nhắc. Được đọc dữ liệu và dùng công cụ chỉ đọc để hiểu tình hình.\n'
    )
    answer = (
        'Trả lời bằng một kế hoạch ngắn: mục tiêu, các bước, việc nào cần người dùng duyệt, '
        'rủi ro chính. Kết thúc bằng một câu hỏi xem người dùng có muốn làm theo kế hoạch '
        'không. Chỉ khi họ đồng ý ở tin sau mới bắt đầu làm thật.]\n\n'
    )
    return PLAN_MARK + ' chỉ đọc và đề xuất.\n' + rules + answer


def la_luot_ke_hoach(user_message) -> bool:
    """Whether this is a `/plan` turn, so its permission can be lowered to read only."""
    found = _PLAN_LINE.search(str(user_message or ''))
    return found is not None


def _one_line(text: str, limit: int = 400) -> str:
    """A `/goal` condition turned into ONE line that is safe inside the square bracket block.

    Square brackets become round ones: the dashboard cuts the block at the first `]` followed by
    two line breaks, so a condition holding `]` would spill half the instructions into the bubble.
    """
    flat = ' '.join(str(text or '').split())
    return flat.translate({ord('['): '(', ord(']'): ')'})[:limit]


def _comment_safe(text: str) -> str:
    """One status line that cannot close the surrounding HTML comment early."""
    return _one_line(text, _STATUS_CHARS).replace('-->', '- ->')


def _added_lines(extra) -> str:
    """Owner messages typed while the /goal ran (2026-11-16), as the block lines that fold them in.

    Typing no longer pauses the goal: the words become part of it, and every later round reads them."""
    kept = [line for line in map(_comment_safe, extra or []) if line]
    recent = kept[-GOAL_MAX_ADDED:]
    if not recent:
        return ''
    heading = (
        'Người dùng đã bổ sung trong lúc mục tiêu chạy (là một phần của mục tiêu, chỉnh hướng làm theo; '
        'lời sau thắng lời trước nếu mâu thuẫn):\n'
    )
    return heading + ''.join('- ' + line + '\n' for line in recent)


def _round_lines(round_no: int, ceiling: int, left: str) -> str:
    """From round 2 on, the previous status twice: in words for the model, and as a hidden JSON line
    for the dashboard."""
    if round_no < 2:
        return ''
    info = json.dumps({'v': round_no, 'n': ceiling, 'left': left}, ensure_ascii=False)
    spoken = f'Vòng trước còn: {left}\n' if left else ''
    return spoken + f'<!-- {GOAL_ROUND_TAG}: {info} -->\n'


def khoi_muc_tieu(
    dieu_kien: str, vong: int = 1, toi_da: int = GOAL_MAX_ROUNDS, left: str = '', them=None
) -> str:
    """The `/goal` instruction block: keep working until the condition holds, report status at the end.

    The browser reads the hidden `<!-- NAOTA_GOAL: {...} -->` line to decide whether to send the next
    round itself. It works like NAOTA_ASK/NAOTA_LESSON: the MODEL proposes, the CODE decides (round
    ceiling, stop when there is no progress, stop when the user steps in).
    """
    condition = _one_line(dieu_kien)
    round_no = int(vong)
    ceiling = int(toi_da)
    previous = _comment_safe(left)
    opening = (
        f'{GOAL_MARK} {condition}\n'
        f'Chế độ làm tới khi đạt, vòng {round_no}/{ceiling}. Làm tiếp phần còn thiếu bằng '
        'công cụ sẵn có, rồi tự kiểm tra bằng dữ liệu thật xem điều kiện trên đã đúng chưa.\n'
    )
    closing = (
        'Cuối câu trả lời LUÔN thêm đúng MỘT dòng ẩn: '
        f'<!-- {GOAL_TAG}: {{"done":true}} --> nếu điều kiện đã đúng và đã kiểm chứng, hoặc '
        f'<!-- {GOAL_TAG}: {{"done":false,"left":"tình trạng và phần còn lại, một câu ngắn"}} --> nếu chưa, hoặc '
        f'<!-- {GOAL_TAG}: {{"done":false,"blocked":"lý do, một câu ngắn"}} --> nếu KHÔNG THỂ làm tiếp vì '
        'thiếu quyền, thiếu công cụ, thiếu kết nối hay thiếu dữ liệu mà chỉ người dùng gỡ được (khi đó đừng '
        'thử lại vô ích). Không báo đã đạt khi chưa kiểm chứng. Cần người dùng quyết định điều gì thì hỏi rõ '
        'rồi dừng.]\n\n'
    )
    middle = _added_lines(them) + _round_lines(round_no, ceiling, previous)
    return opening + middle + closing


def doc_muc_tieu(text: str):
    """The LAST hidden NAOTA_GOAL line of an answer, as {'done': bool, 'left': str}, or None.

    None means the model did not report (or reported something broken). The caller treats that as
    "unknown" and STOPS rather than guessing "not done yet": guessing wrong that way is a loop that
    burns tokens on its own.
    """
    matches = list(_GOAL_STATUS.finditer(str(text or '')))
    if not matches:
        return None
    status = None
    with contextlib.suppress(ValueError, TypeError):
        status = json.loads(matches[-1].group(1))
    if not isinstance(status, dict):
        return None
    done = status.get('done')
    if not isinstance(done, bool):
        return None
    result = {'done': done, 'left': str(status.get('left') or '').strip()[:_STATUS_CHARS]}
    reason = str(status.get('blocked') or '').strip()[:_STATUS_CHARS]
    if reason and not done:
        result['blocked'] = reason
    return result


def _has_text(row) -> bool:
    """A user or assistant message with actual text."""
    return row.get('role') in ('user', 'assistant') and bool((row.get('content') or '').strip())


async def _compact_by_summary(store, sid, total, prov, api_key, model, api_stream, keep):
    """The API engine path of `/compact`: fold the older part into `compact_summary`."""
    if not api_key or prov not in _COMPACTABLE_PROVIDERS:
        return {'ok': False, 'ly_do': 'khong_ho_tro', 'so_tin': total}
    already = int((store.get_session(sid) or {}).get('compact_count') or 0)
    if total - keep - already < 1:
        # Nothing older than the kept window is left to fold: it is already compact, not an error.
        return {'ok': True, 'cach': 'da_gon', 'so_tin': total, 'da_nen': already}
    folded = await compaction.maybe_compact(
        store, sid, prov, api_key, model, api_stream, keep=keep, min_chunk=1
    )
    if not folded:
        return {'ok': False, 'ly_do': 'loi_tom_tat', 'so_tin': total}
    now_folded = int((store.get_session(sid) or {}).get('compact_count') or 0)
    return {'ok': True, 'cach': 'tom_tat', 'so_tin': total, 'da_nen': now_folded}


async def nen_phien(store, sid, *, kind, prov, api_key, model, api_stream, giu=_KEEP_RECENT):
    """`/compact`: compact conversation `sid` RIGHT NOW instead of waiting for the automatic threshold.

    Two paths, chosen by the session's brain, because the two engine families hold context
    differently:

    - **API engines** (OpenRouter, OpenAI, Claude API, Gemini, Groq): the older part is folded into
      the `compact_summary` (the same machinery as background compaction), and only the `giu` most
      recent messages stay as they are. The next turn sends the summary plus that tail instead of the
      whole history.
    - **Subscription engines** (Claude Code, Codex, Grok, Antigravity): these keep a native thread of
      their own, and the bulk lives there (tool results, agentic loops) rather than in Naota's
      transcript. Compacting means dropping that native thread; on the next turn Naota opens a fresh
      one and primes it from the stored transcript (`compaction.bootstrap_prompt`). There is no
      summary step, because a subscription plan has no API key for a separate summary request.

    The dict carries `ok` plus `cach` or `ly_do`, so the interface tells the truth and never boasts
    of a compaction that did not happen.
    """
    try:
        messages = list(filter(_has_text, store.get_messages(sid)))
    except Exception as exc:  # noqa: BLE001 - a broken session store is reported, not raised
        print(f'[nen_phien] đọc tin lỗi: {type(exc).__name__}: {exc}', file=sys.stderr)
        return {'ok': False, 'ly_do': 'loi_doc', 'so_tin': 0}
    total = len(messages)
    if total < _MIN_MESSAGES_TO_COMPACT:
        return {'ok': False, 'ly_do': 'ngan', 'so_tin': total}
    if kind == 'api':
        return await _compact_by_summary(store, sid, total, prov, api_key, model, api_stream, giu)
    # Subscription engine: throw away the engine's own thread.
    dropped = store.clear_native_threads(sid)
    if not dropped:
        # No native thread holds context (a new session, or an engine such as Antigravity that
        # rebuilds from the transcript every turn): nothing to throw away, and the reply says so.
        return {'ok': True, 'cach': 'khong_co_mach', 'so_tin': total}
    store.mark_thread_rotated(sid)
    # The context meter goes back to 0 until the next turn; failing to reset it is harmless.
    with contextlib.suppress(Exception):
        store.set_last_input_tokens(sid, 0)
    return {'ok': True, 'cach': 'xoay_mach', 'so_tin': total, 'mach': list(dropped)}


# ---- formatting for text-only channels (Telegram); the web gets raw JSON and translates it with i18n ----


def _trim_decimal(text: str) -> str:
    return text.rstrip('0').rstrip('.').replace('.', ',')


def gon_so(n) -> str:
    """84300 -> '84,3k', 1250000 -> '1,25M'. Small numbers stay as they are."""
    try:
        amount = float(n or 0)
    except (TypeError, ValueError):
        return '0'
    if amount >= 1_000_000:
        return _trim_decimal(f'{amount / 1_000_000:.2f}') + 'M'
    if amount >= 1000:
        return _trim_decimal(f'{amount / 1000:.1f}') + 'k'
    return str(int(amount))


def _usage_line(label: str, totals: dict) -> str:
    totals = totals or {}
    turns = int(totals.get('turns') or 0)
    if turns == 0:
        return localefmt.chu(f'{label}: chưa có lượt nào.', f'{label}: no turns yet.')
    tokens_in = gon_so(totals.get('in'))
    tokens_out = gon_so(totals.get('out'))
    line = localefmt.chu(
        f'{label}: {turns} lượt, {tokens_in} token vào, {tokens_out} token ra',
        f'{label}: {turns} turns, {tokens_in} tokens in, {tokens_out} tokens out',
    )
    cost = float(totals.get('cost') or 0)
    cost_part = f', ~${cost:.2f}' if cost > 0 else ''
    return line + cost_part + '.'


def _model_line(row: dict) -> str:
    turns = int(row.get('turns') or 0)
    tokens = gon_so((row.get('in') or 0) + (row.get('out') or 0))
    head = f"  - {row.get('provider', '?')} {row.get('model', '')}: "
    return head + localefmt.chu(f'{turns} lượt, ', f'{turns} turns, ') + f'{tokens} token'


def dinh_dang_muc_dung(summary: dict, openrouter=None) -> str:
    """`usage_store.summary()` (plus the OpenRouter balance when known) as text for Telegram."""
    data = summary or {}
    today = data.get('today') or {}
    ever = data.get('all_time') or {}
    lines = [
        localefmt.chu(
            '📈 Mức dùng Naota (số Naota tự đo)', '📈 Naota usage (as measured by Naota)'
        ),
        _usage_line(localefmt.chu('Hôm nay', 'Today'), today.get('total') or {}),
    ]
    lines += [_model_line(row) for row in (today.get('items') or [])[:5]]
    lines.append(
        _usage_line(localefmt.chu('Từ trước tới nay', 'All time'), ever.get('total') or {})
    )
    if openrouter and openrouter.get('remaining') is not None:
        balance = float(openrouter['remaining'])
        lines.append(
            localefmt.chu(
                f'Số dư OpenRouter: ${balance:.2f}', f'OpenRouter balance: ${balance:.2f}'
            )
        )
    return '\n'.join(lines)


# Board columns in the order Telegram lists them, with the Vietnamese and English headings.
_COLUMNS = (
    ('running', 'Đang chạy', 'Running'),
    ('review', 'Chờ duyệt', 'Awaiting review'),
    ('blocked', 'Tạm dừng, Naota đang lo', 'Paused, Naota is on it'),
    ('ready', 'Sẵn sàng', 'Ready'),
    ('todo', 'Chờ làm', 'To do'),
    ('triage', 'Mới nhận', 'New'),
)


def _orchestration_note(mode: str):
    """A warning line when the board does not run on its own, else None."""
    if mode == 'off':
        return localefmt.chu(
            '⚠ Tự vận hành đang TẮT: việc chỉ nằm trong hàng đợi, chưa chạy. '
            'Bật ở trang Nhiệm vụ trên dashboard.',
            '⚠ AI self-driving is OFF: work only sits in the queue and does not run. '
            'Turn it on from the Tasks page on the dashboard.',
        )
    if mode == 'manual':
        return localefmt.chu(
            'Tự vận hành ở chế độ thủ công: việc chỉ chạy khi bấm Chạy ở trang Nhiệm vụ.',
            'AI self-driving is manual: work only runs when you click Run on the Tasks page.',
        )
    return None


def _column_lines(heading: str, tasks: list, per_column: int) -> list:
    lines = [f'{heading} ({len(tasks)}):']
    for task in tasks[:per_column]:
        title = str(task.get('title') or task.get('id') or '?')[:70]
        lines.append(f'  - {title}')
    hidden = len(tasks) - per_column
    if hidden > 0:
        lines.append(localefmt.chu(f'  ... và {hidden} việc nữa', f'  ... and {hidden} more'))
    return lines


def dinh_dang_viec(view: dict, moi_cot: int = 5) -> str:
    """The Kanban `board_view` as text for Telegram: what is running, queued or stuck."""
    board = view or {}
    columns = board.get('columns') or {}
    counts = board.get('counts') or {}
    lines = [localefmt.chu('📋 Việc nền của Naota', '📋 Naota background work')]
    note = _orchestration_note(str(board.get('orchestration') or '').lower())
    if note:
        lines.append(note)
    shown_any = False
    for key, heading_vi, heading_en in _COLUMNS:
        tasks = columns.get(key) or []
        if tasks:
            shown_any = True
            lines += _column_lines(localefmt.chu(heading_vi, heading_en), tasks, moi_cot)
    if not shown_any:
        lines.append(
            localefmt.chu('Không có việc nào đang chạy hay chờ.', 'Nothing is running or waiting.')
        )
    finished = int(board.get('completed_24h') or 0)
    if finished or counts.get('done'):
        lines.append(
            localefmt.chu(
                f'Xong trong 24 giờ qua: {finished}.', f'Done in the last 24 hours: {finished}.'
            )
        )
    return '\n'.join(lines)


def dinh_dang_bo_nho(noi_dung: str, toi_da: int = 3000) -> str:
    """The memory index (memory/MEMORY.md) as text for Telegram, cut to fit one message."""
    body = str(noi_dung or '').strip()
    if body == '':
        return localefmt.chu(
            'Brain này chưa có bộ nhớ dài hạn nào (memory/MEMORY.md trống). '
            'Nói "nhớ giúp ... " là Naota tự ghi.',
            'This brain has no long-term memory yet (memory/MEMORY.md is empty). '
            'Say "remember ..." and Naota writes it down.',
        )
    if len(body) > toi_da:
        more = localefmt.chu(
            '\n... (còn nữa, mở memory/MEMORY.md để xem đủ)',
            '\n... (more, open memory/MEMORY.md for the rest)',
        )
        body = body[:toi_da].rstrip() + more
    title = localefmt.chu(
        '🧠 Bộ nhớ dài hạn của brain này\n\n', '🧠 Long-term memory of this brain\n\n'
    )
    return title + body
