"""Keeping long conversations small: rolling summaries for API engines, thread rotation for
subscription engines.

API engines (openrouter, openai, anthropic-api, gemini) resend the whole history every turn. The
old _trim_history simply dropped whatever fell outside the last 12 messages, so on a long session
the model forgot everything discussed earlier.

The approach follows the session_memory_compaction idea from anthropics/claude-cookbooks:
- after each turn, once the history OUTSIDE the window holds at least MIN_CHUNK messages not yet
  summarised, one background request folds the previous summary and the new chunk into a new
  summary, stored in sessions.compact_summary plus compact_count (how many leading messages it
  covers);
- the next turn seeds its history by skipping those compact_count messages and inserting the
  summary as a second system message, so the model keeps the thread without the payload growing;
- CLI engines (Claude Code) manage their own context and never come through here.
"""

import os
import sys

MAX_HISTORY_MSGS = 12  # most recent messages kept word for word (about 6 question/answer pairs)
MIN_CHUNK = 6  # old messages needed before a summary request is worth paying for
MAX_SUMMARY_CHARS = 6000
_MSG_CLIP = 1500  # each message fed to the summary prompt is cut to about this many characters

# Character ceiling of the history used to seed a fresh thread. THIS is where context is really
# lost, not the rotation threshold further down, and the two pull against each other in a way
# that surprises: the higher the threshold, the rarer the rotation, but the further each one
# falls. From a 120k threshold, landing on 60,000 characters (~20k tokens) keeps a sixth; from
# 1 million, the same ceiling keeps a fiftieth.
#
# So the threshold stays at 1 million to avoid needless cuts, and this ceiling is raised so a
# rotation does not free-fall: 300,000 characters is about 100k tokens, enough for a long working
# session and still far below the million tokens just dropped.
CODEX_BOOTSTRAP_MAX_CHARS = 300_000

# Antigravity CLI (`agy`) has no thread resume, so this history pack is sent again EVERY turn, not
# once per rotation as with Codex or Claude Code. 300,000 characters a turn burns the Google plan
# quota, and on Windows (32k command line) it becomes a context file the model must open itself;
# the longer that file, the likelier the file tool cuts it before the question at the end, and the
# model answers an old question after reading only the first half.
# NAOTA_AGY_BOOTSTRAP_MAX_CHARS overrides it for a machine that needs another value.
#
# Why 45,000 and not 100,000 (measured). The number has to fit, together with the system prompt,
# under `antigravity_cli._tran_argv()`, and that ceiling counts BYTES (120,000 on Linux), not
# characters. The two constants live in different files and quietly contradicted each other
# for a long time.
#
# Real measurements, not estimates:
#   - bytes per character of Vietnamese text in docs/dev: 1.202 (1.21 used, for safety);
#   - `build_system_prompt` plus the channel block on the sample brain: 46,179 characters
#     (CLAUDE.md 33,577; the rest is the agentic layer, capability index, skill router and the
#     8,412-character channel block);
#   - room left for history: 120,000 x 0.97 / 1.21 - 48,000 = 48,198 characters.
#
# 45,000 is therefore the largest value that still leaves a margin. `test_ba_loi_tran_prompt.py`
# keeps that arithmetic so the two constants cannot drift apart unnoticed again.
#
# What happens past the ceiling, stated at its real weight: `_chon_duong` does not jump straight
# to the file route. It tries STDIN first (`duong_prompt_dai`), which has no ceiling, and only a
# machine where no stdin recipe works falls back to the file, the expensive route (the model has
# to open the file, one more tool round). Lowering this number helps in two ways, the second the
# surer one:
#   1. machines on the file route save one tool round per turn;
#   2. on EVERY machine using the file route, a shorter file is cut less often by the file tool.
#      That bug WAS reported (the model read the first half and answered an old question); the
#      previous cut (300,000 -> 100,000) was for the same reason, and 100,000 was still enough
#      to trigger it.
#
# The trade-off, said plainly: `agy` cannot resume, so this pack is its whole memory of the chat.
# 45,000 characters is roughly 20 to 30 ordinary turns, in exchange for no more answers to old
# questions. `bootstrap_prompt` keeps the MOST RECENT part and never cuts `summary`, so what falls
# out is the oldest turns, not a random selection.
#
# On WINDOWS the ceiling is 30,000 UTF-16 units, so the system prompt alone already does not fit
# whatever this number is. The argv route is dead there; stdin is the right route and
# `duong_prompt_dai` already prefers it. Do not optimise in the wrong direction.
_AGY_DEFAULT_CHARS = 45_000
try:
    AGY_BOOTSTRAP_MAX_CHARS = max(
        20_000, int(os.environ.get('NAOTA_AGY_BOOTSTRAP_MAX_CHARS') or _AGY_DEFAULT_CHARS)
    )
except (TypeError, ValueError):
    AGY_BOOTSTRAP_MAX_CHARS = _AGY_DEFAULT_CHARS

# Line separating the packed history from the current question inside bootstrap_prompt. Engines
# that need the real question back (antigravity_cli.cau_hoi_moi_nhat) search for EXACTLY this
# text, so it is a shared constant: change it here and it changes there.
CURRENT_REQUEST_MARKER = '[YÊU CẦU HIỆN TẠI]'

# An uncompacted tail longer than this is compacted SYNCHRONOUSLY inside the turn, before sending,
# so the old part lands in the summary instead of being dropped without a word. Typical after a
# switch from a Claude engine (CLI, which writes no summary) to an API engine mid-conversation, or
# when the background compaction has not started yet.
SYNC_COMPACT_TAIL = 24

# Subscription engine threads (Claude Code, Codex) -------------------------------------------
#
# These engines keep their own thread: Naota passes `--resume <id>` and they resend the whole
# transcript on their side. So the LARGEST part of each turn is out of reach of every context
# saving Naota has; Phase 8 trimmed the rules to a few hundred tokens while the old thread still
# dragged hundreds of thousands along. Measured: 36k on the first turn of a chat, 191k a few turns
# later, one turn at 412k, while that brain's rules, memory and tool descriptions came to about
# 10.6k, under 3% of the heaviest turn.
#
# Naota cannot edit the middle of their thread, but it can do one thing: once the thread has
# grown past a threshold, STOP resuming, open a NEW thread and seed it with the transcript kept in
# SQLite (codex_bootstrap_prompt below). The price is the implicit context the engine held, so the
# threshold must be high enough to trigger only on threads that really are too long.
#
# 1 million, chosen after real use, and the measurements back it. Three turns in a row of one
# chat: 83k, then 552k (a weather lookup where Codex ran a whole web-search loop), then 36k. A
# HEAVY turn is usually heavy because of its own work, not the thread length, and the thread
# shrinks again on the next turn.
#
# The first version's 120k was crossed on nearly every turn, which meant rotating constantly:
# each rotation throws away the implicit context the engine holds, for almost nothing in return.
# The anti-churn mark below limits that, but limiting a wrong behaviour is not as good as not
# doing it.
SUBSCRIPTION_THREAD_MAX_TOKENS = 1_000_000

# Messages that must accumulate after a rotation before another one is allowed.
#
# Why it exists, and why it matters more than it looks. Most input tokens of a subscription
# engine come NOT from thread length but from its inner agentic loop: one Codex turn calls the
# model several rounds, each resending all the context gathered so far. Measurements show exactly
# that: the model wrote only 266 to 1,496 tokens while reading 35k to 412k. A HEAVY turn may be
# heavy from its work rather than its thread, and rotating then helps nothing: the next turn is
# just as heavy, rotates again, and each rotation makes Naota forget the implicit context the
# engine was holding. This mark requires real progress (two more question/answer pairs) first.
SUBSCRIPTION_ROTATE_MIN_MSGS = 4


def _int_or(value, fallback):
    """int(value or 0), or `fallback` when it cannot be read as an integer."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return fallback


def nen_mach_thue_bao(
    last_input_tokens,
    nguong: int = SUBSCRIPTION_THREAD_MAX_TOKENS,
    msg_count=None,
    rotated_at=None,
    min_msgs: int = SUBSCRIPTION_ROTATE_MIN_MSGS,
) -> bool:
    """Whether a subscription engine's thread is due for rotation.

    It is a function of its own because it is a DECISION, not a comparison: it trades implicit
    context for tokens, so it has to be testable, tunable and explainable. Junk values (None,
    strings, negatives) all mean "not yet": missing a rotation beats cutting the thread of someone
    in mid-sentence.

    Both must hold: the previous turn exceeded the token threshold, AND enough new messages arrived
    since the last rotation (see SUBSCRIPTION_ROTATE_MIN_MSGS)."""
    tokens = _int_or(last_input_tokens, None)
    if tokens is None:
        return False
    threshold = _int_or(nguong, SUBSCRIPTION_THREAD_MAX_TOKENS)
    if threshold <= 0 or tokens <= threshold:
        return False
    last_rotation = _int_or(rotated_at, 0)
    if last_rotation <= 0:
        return True  # never rotated: nothing to wait for
    messages_now = _int_or(msg_count, None)
    if messages_now is None:
        return True  # an unreadable message count must not block the decision
    return messages_now - last_rotation >= max(1, int(min_msgs or 1))


def subscription_context_tokens(row, provider):
    """The measured request size for this provider when there is one, else the legacy turn
    total."""
    if row.get('last_context_provider') == provider:
        measured = _int_or(row.get('last_context_input_tokens'), 0)
        if measured > 0:
            return measured
    return _int_or(row.get('last_input_tokens'), 0)


def next_turn_rotates(last_input_tokens, msg_count, rotated_at) -> bool:
    """Asked right after a turn ends: will this conversation's NEXT turn open a new thread?

    The rule of `nen_mach_thue_bao`, one message later, because the next turn stores the owner's
    message before deciding. claude_warm.prepare_new_thread uses it to open the new thread's
    process early, so it must never say yes where the real rule says no: a false yes closes a
    process the next turn could have reused."""
    current = _int_or(msg_count, None)
    if current is None:
        return False
    return nen_mach_thue_bao(last_input_tokens, msg_count=current + 1, rotated_at=rotated_at)


# Cold-cache rule (spec 2026-11-naota-nhe-token-spec.md section 5.5) -------------------------
#
# A subscription engine's prompt cache lives about an hour after its last use. Return to a long
# chat after a longer break and the next turn writes the WHOLE native thread back into the cache
# (system prompt, tools, every earlier turn with every tool result) at write price, to say one
# more sentence. The spec measured this as Naota's single most wasteful cost: a 200k thread
# rewritten for one question.
#
# The rule: once the cache is surely cold, and the native thread is much larger than a fresh
# thread seeded from the saved transcript would be, drop the native thread and seed a new one
# (`bootstrap_prompt`), as the size rule above does. The native thread is mostly tool results and
# agentic loops the transcript does not carry, so the fresh one is usually a fraction of it, with
# every question and answer of the chat still present.
#
# What it gives up: the tool results the engine still held; the model re-reads a file when it
# needs one. Hence the rule fires only when the saving is large (fresh thread at most half the
# old) and only once the cache is gone anyway: rotating a WARM thread would discard a cheap read,
# rotating a cold one only an expensive rewrite. A chat kept warm (cache_keepwarm.py) is not cold
# and keeps its thread.
COLD_CACHE_TTL_S = 60 * 60
# Transcript characters per token, on the LOW side for Vietnamese: overestimating the fresh
# thread's tokens only makes the rule fire less often.
COLD_CHARS_PER_TOKEN = 2.5
# What every thread carries whatever its length: the system prompt, tool schemas and channel
# block. Measured at 57,000 to 66,000 tokens on the Claude Code lane (spec section 1); the upper
# end keeps the fresh-thread estimate on the safe side.
COLD_FIXED_TOKENS = 66_000
# The fresh thread may cost at most this share of the old one, or the rule stays out of the way.
COLD_MAX_FRESH_SHARE = 0.5


def _fresh_thread_tokens(transcript_chars: int) -> float:
    """Estimated input of a thread seeded from `transcript_chars` characters of saved chat."""
    seeded = min(transcript_chars, CODEX_BOOTSTRAP_MAX_CHARS)
    return COLD_FIXED_TOKENS + seeded / COLD_CHARS_PER_TOKEN


def cold_cache_rotates(
    context_tokens,
    idle_seconds,
    transcript_chars,
    msg_count=None,
    rotated_at=None,
    ttl_seconds: int = COLD_CACHE_TTL_S,
) -> bool:
    """Whether a subscription thread should be re-seeded because its prompt cache went cold.

    `context_tokens` is the input of the previous turn's last request (the thread's real size),
    `idle_seconds` the time since the cache was last used (last reply or last warm keep-warm ping),
    `transcript_chars` the length of the saved user and assistant text that would seed the new
    thread. All three must be known; any missing or broken value answers no, since cutting a live
    thread by mistake is worse than paying for one rewrite. The anti-churn mark of the size rule
    applies too: a thread just rotated needs real progress before it may rotate again."""
    try:
        size = int(context_tokens or 0)
        idle = float(idle_seconds or 0)
        chars = int(transcript_chars or 0)
        ttl = float(ttl_seconds or 0)
    except (TypeError, ValueError):
        return False
    if min(size, chars, ttl) <= 0 or idle <= ttl:
        return False
    if _fresh_thread_tokens(chars) > size * COLD_MAX_FRESH_SHARE:
        return False
    try:
        last_rotation = int(rotated_at or 0)
        messages_now = int(msg_count or 0)
    except (TypeError, ValueError):
        return True
    if last_rotation <= 0:
        return True
    return messages_now - last_rotation >= SUBSCRIPTION_ROTATE_MIN_MSGS


def cold_cache_saving(context_tokens, transcript_chars) -> int:
    """Tokens the fresh thread should save on the rotating turn, for the line shown in the chat."""
    try:
        fresh = _fresh_thread_tokens(int(transcript_chars or 0))
        return max(0, int(int(context_tokens or 0) - fresh))
    except (TypeError, ValueError):
        return 0


SUMMARY_HEADER = (
    '[Tóm tắt phần đầu hội thoại - đã nén để tiết kiệm context. '
    'Coi đây là ký ức về những gì hai bên đã trao đổi trước đó:]\n'
)

_CHAT_ROLES = ('user', 'assistant')


def _spoken(messages) -> list:
    """User and assistant messages that carry some text, in their original order."""
    return [
        message
        for message in messages
        if message.get('role') in _CHAT_ROLES and (message.get('content') or '').strip()
    ]


def _without_leading_replies(messages: list) -> list:
    """Drop assistant messages at the front: Anthropic requires the first message after the
    system ones to come from the user."""
    start = 0
    while start < len(messages) and messages[start].get('role') == 'assistant':
        start += 1
    return messages[start:]


def bootstrap_prompt(
    raw_msgs, current_prompt: str, max_chars: int = CODEX_BOOTSTRAP_MAX_CHARS, summary: str = ''
) -> str:
    """Pack the SQLite transcript into ONE prompt that seeds a new conversation thread.

    Used by every engine that keeps its own thread (Codex, Claude Code) in three cases: an old
    session with no thread id yet, a rollout lost on this machine, and a thread Naota chose to
    rotate because it grew too large. Once the engine reports the new thread, later turns resume
    natively and this transcript is not resent.

    The MOST RECENT messages are kept within the character budget; current_prompt is always kept
    whole.

    `summary` is the session's compacted summary of its early part, if it has one. It goes BEFORE
    the transcript and is never cut, because one summary line stands for dozens of turns already
    outside the budget; dropping it for two more raw turns is the wrong trade. Sessions on
    subscription engines usually have none (the background compactor only runs for API-key
    engines), and then this part is empty and nothing changes."""
    history = _spoken(raw_msgs or [])
    recap = str(summary or '').strip()
    if not history:
        return current_prompt

    # The bracketed markers stay as they are: usage_index.CHAT_RESUME_MARKER and antigravity_cli
    # look for them, and SUMMARY_HEADER is how a stored summary is recognised. Only the sentence
    # meant for the model is in English (2026-11-15).
    opening = (
        '[KHÔI PHỤC NGỮ CẢNH HỘI THOẠI]\n'
        'The parts below are the real history of this same Naota conversation. '
        'Continue the thread; do not treat them as new requests to redo. Every question in the '
        f'history HAS already been answered; answer only the {CURRENT_REQUEST_MARKER} part at the '
        'end.\n'
    )
    if recap:
        opening = f'{opening}{SUMMARY_HEADER}{recap}\n'
    closing = f'\n[HẾT LỊCH SỬ]\n\n{CURRENT_REQUEST_MARKER}\n'
    room = max(1000, int(max_chars)) - len(opening) - len(closing) - len(current_prompt)
    kept = []
    clipped = False
    for message in reversed(history):
        speaker = 'User' if message.get('role') == 'user' else 'Naota'
        block = f'\n<{speaker}>\n{message.get("content") or ""}\n</{speaker}>\n'
        if len(block) > room:
            clipped = True
            if not kept and room > 300:
                # The latest message alone is too long: keep its end, where the newest conclusion
                # or state usually sits.
                kept.append('\n[...start of the message left out...]\n' + block[-room:])
            break
        kept.append(block)
        room -= len(block)
    gap = '\n[...older history left out...]\n' if clipped else ''
    return opening + gap + ''.join(reversed(kept)) + closing + current_prompt


# Older name, still used by many callers. The function was never Codex-specific and Claude Code
# now shares it, so the main name says what it does.
codex_bootstrap_prompt = bootstrap_prompt


def trim_history(messages, max_msgs: int = MAX_HISTORY_MSGS):
    """Keep the leading RUN of system messages (system prompt and compacted summary) plus the last
    max_msgs messages, minus any assistant messages at the front of that tail (see
    _without_leading_replies). Returns a new list and leaves the input alone; an input already
    short enough comes back as the same object."""
    if not messages:
        return messages
    system_count = 0
    while system_count < len(messages) and messages[system_count].get('role') == 'system':
        system_count += 1
    if len(messages) - system_count <= max_msgs:
        return messages
    recent = _without_leading_replies(messages[len(messages) - max_msgs :])
    return messages[:system_count] + recent


def seed_messages(store, conv_sid, raw_msgs):
    """History that seeds one chat turn, with the compacted beginning replaced by its summary as a
    system message. raw_msgs is the user/assistant list in time order, empty ones removed."""
    session = store.get_session(conv_sid) or {}
    recap = (session.get('compact_summary') or '').strip()
    covered = int(session.get('compact_count') or 0)
    if not recap or covered <= 0:
        return raw_msgs
    rest = raw_msgs[covered:] if covered < len(raw_msgs) else []
    return [{'role': 'system', 'content': SUMMARY_HEADER + recap}] + rest


async def prepare_history(
    head,
    store,
    conv_sid,
    raw_msgs,
    prov,
    api_key,
    model,
    api_stream,
    keep: int = MAX_HISTORY_MSGS,
    sync_tail: int = SYNC_COMPACT_TAIL,
):
    """The history payload of one API-engine turn, built without EVER dropping context silently.

    `head` holds the leading system messages (system prompt and the model line). `raw_msgs` is the
    user/assistant history in time order WITHOUT the current user message, which the caller adds.

    Returns head + [compacted summary, if any] + the tail not yet compacted. Unlike the old
    trim_history (a hard 12 most recent messages, cutting older ones even with no summary, so a
    long session, or one just switched from a Claude/CLI engine to an API engine, lost its memory),
    old messages leave the payload here ONLY once a summary covers them. An uncompacted tail that is
    too long is compacted SYNCHRONOUSLY first (one request, holding the turn for a moment) so the
    old part folds into the summary before sending. Rare; mostly the first API turn after a chat
    run on Claude Code."""
    session = store.get_session(conv_sid) or {}
    pending = max(0, len(raw_msgs) - int(session.get('compact_count') or 0))
    if pending > sync_tail:
        # min_chunk=1 forces a compaction even of a small old part, as long as there is one.
        await maybe_compact(
            store, conv_sid, prov, api_key, model, api_stream, keep=keep, min_chunk=1
        )
    return [*head, *seed_messages(store, conv_sid, raw_msgs)]


_LANG_SAMPLE_CLIP = 300


def _language_rule(chunk) -> str:
    """The language rule that closes the summary prompt.

    The summary is injected ahead of every later turn, so it must be in the user's own language: a
    summary in the language of Naota's replies (or of this Vietnamese prompt) would drag an English
    speaker's next answers into Vietnamese. The rule looks only at User lines, sits at the end of
    the prompt (where a model weighs most) and quotes the user's latest typed words as reference."""
    # Adapted from Hermes Agent (MIT, Nous Research): agent/context_compressor.py
    typed = [str(m.get('content') or '').strip() for m in chunk if m.get('role') == 'user']
    typed = [text for text in typed if text]
    # Blocks the app puts in front of a message (an open file, a channel note) begin with "[" and
    # are not the user's words; they are only used when nothing else is left.
    authored = [text for text in typed if not text.startswith('[')] or typed
    if not authored:
        return (
            'NGÔN NGỮ: đoạn này không có lời User. Viết tóm tắt bằng ngôn ngữ chủ đạo của đoạn hội '
            'thoại, không dịch.'
        )
    latest = authored[-1][:_LANG_SAMPLE_CLIP]
    return (
        "NGÔN NGỮ (bắt buộc): viết tóm tắt bằng ĐÚNG ngôn ngữ của các dòng 'User:', KHÔNG theo "
        "ngôn ngữ của các dòng 'Naota:', của tóm tắt cũ hay của chính hướng dẫn này. Giữ nguyên, "
        'không dịch: tên riêng, đường dẫn, tên công cụ, code. Lời User gần nhất để đối chiếu ngôn '
        f'ngữ:\n<<<\n{latest}\n>>>'
    )


def _transcript_line(message) -> str:
    text = message.get('content') or ''
    if len(text) > _MSG_CLIP:
        text = text[:_MSG_CLIP] + ' (...)'
    speaker = 'User: ' if message.get('role') == 'user' else 'Naota: '
    return speaker + text


async def _summarize(old, chunk, prov, api_key, model, api_stream):
    """Ask the provider to fold `old` (the previous summary, possibly empty) and `chunk` (a list of
    user/assistant messages) into a new summary, stripped and clipped to MAX_SUMMARY_CHARS.
    Returns '' when the provider fails or answers nothing; the caller picks the fallback."""
    conversation = '\n\n'.join(_transcript_line(message) for message in chunk)
    prompt = (
        'Bạn đang nén lịch sử hội thoại giữa User và trợ lý Naota để tiết kiệm context.\n\n'
        f'TÓM TẮT HIỆN CÓ (các phần trước đó nữa):\n{old or "(chưa có)"}\n\n'
        f'ĐOẠN HỘI THOẠI MỚI CẦN GỘP THÊM:\n{conversation}\n\n'
        'Viết TÓM TẮT MỚI gộp cả hai (tối đa ~350 từ), giữ lại: chủ đề chính, quyết định đã chốt, '
        'con số/tên riêng/đường dẫn quan trọng, việc đang dang dở, sở thích hay yêu cầu User đã '
        "nêu. Bỏ chào hỏi xã giao. Viết gọn dạng gạch đầu dòng '- '. CHỈ in tóm tắt, không mở "
        f'bài.\n\n{_language_rule(chunk)}'
    )
    pieces = []
    request = [{'role': 'user', 'content': prompt}]
    async for event in api_stream(prov, api_key, model, request, 'off'):
        kind = event.get('type')
        if kind == 'error':
            print(f'[compact] provider lỗi: {event.get("content")}', file=sys.stderr)
            return ''
        if kind == 'text':
            pieces.append(event.get('content') or '')
    return ''.join(pieces).strip()[:MAX_SUMMARY_CHARS]


async def maybe_compact(
    store,
    conv_sid,
    prov,
    api_key,
    model,
    api_stream,
    keep: int = MAX_HISTORY_MSGS,
    min_chunk: int = MIN_CHUNK,
):
    """Runs in the BACKGROUND after a chat turn: fold the old history about to leave the window
    into compact_summary. api_stream is main._api_stream, injected so tests need no network.
    True when it compacted. A failure here must NEVER break the chat turn: it is logged and
    swallowed, and the next turn still has the trim fallback."""
    try:
        history = _spoken(store.get_messages(conv_sid))
        session = store.get_session(conv_sid) or {}
        covered = int(session.get('compact_count') or 0)
        previous = (session.get('compact_summary') or '').strip()
        boundary = len(history) - keep
        if boundary - covered < min_chunk:
            return False
        folded = await _summarize(
            previous, history[covered:boundary], prov, api_key, model, api_stream
        )
        if not folded:
            return False
        store.set_compact(conv_sid, folded, boundary)
        return True
    except Exception as error:
        print(f'[compact] {type(error).__name__}: {error}', file=sys.stderr)
        return False


def _split_mem(msgs):
    """Split an IN-MEMORY history into (head, prev_summary, convo):
    head is the FIXED leading system messages (system prompt and the model line), prev_summary
    the text of an earlier compacted-summary system message with SUMMARY_HEADER removed (or ""),
    convo the user/assistant messages with content, in time order.
    A summary system message is told from a fixed one by SUMMARY_HEADER at the start of its text."""
    head, prev_summary = [], ''
    index = 0
    for index, message in enumerate(msgs):
        if message.get('role') != 'system':
            break
        text = message.get('content') or ''
        if text.startswith(SUMMARY_HEADER):
            prev_summary = text[len(SUMMARY_HEADER) :].strip()
        else:
            head.append(message)
    else:
        index = len(msgs)
    return head, prev_summary, _spoken(msgs[index:])


async def compact_mem(
    msgs,
    prov,
    api_key,
    model,
    api_stream,
    keep: int = MAX_HISTORY_MSGS,
    min_chunk: int = MIN_CHUNK,
):
    """Compact a history held IN MEMORY, for Telegram sessions (they keep sess['or'] in RAM rather
    than rebuilding it from SQLite every turn like the dashboard). Instead of a hard trim_history,
    the old part leaving the window is SUMMARISED (folded with the earlier summary) and inserted as
    a system message right after the head, rather than CUT silently; a long Telegram session, or
    one just switched from a Claude engine to an API engine, keeps its early memory (the same
    class of bug fixed for the dashboard).

    Input and output have the same shape: [fixed system...] (+ [earlier summary system]) +
    user/assistant... A NEW list is returned and the input is left alone. Too little old history
    to justify a summary request leaves it as it is; a failed summary (provider error) falls back
    to trim_history so the payload stays bounded."""
    try:
        head, prev_summary, convo = _split_mem(msgs)
        boundary = len(convo) - keep
        if boundary < min_chunk:
            return list(msgs)
        new_summary = await _summarize(
            prev_summary, convo[:boundary], prov, api_key, model, api_stream
        )
        if not new_summary:
            return trim_history(msgs, keep)
        recap = {'role': 'system', 'content': SUMMARY_HEADER + new_summary}
        return [*head, recap, *_without_leading_replies(convo[boundary:])]
    except Exception as error:
        print(f'[compact_mem] {type(error).__name__}: {error}', file=sys.stderr)
        return trim_history(msgs, keep)
