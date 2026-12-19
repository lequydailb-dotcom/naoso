"""Stops long chats from growing without bound: rolling summaries for engines billed per API call,
fresh threads for engines that run on a subscription.

API engines (openrouter, openai, anthropic-api, gemini) send the full history again on every turn.
The earlier _trim_history kept only the last 12 messages and threw the rest away, so a long chat
lost all memory of how it started.

What replaced it borrows the session-memory compaction recipe from anthropics/claude-cookbooks:
- when a turn ends and the history outside the live window holds MIN_CHUNK or more messages that
  no summary covers yet, one background call merges the old summary with that chunk; the result
  goes to sessions.compact_summary, and compact_count records how many leading messages it covers;
- the following turn skips those compact_count messages and puts the summary in a second system
  message instead, so the model still knows the story while the request stays small;
- CLI engines (Claude Code) handle their own context and never call into this module."""

import os
import sys

MAX_HISTORY_MSGS = 12  # newest messages sent verbatim, roughly six question and answer pairs
MIN_CHUNK = 6  # fewer old messages than this are not worth the cost of a summary request
MAX_SUMMARY_CHARS = 6000
_CLIP_PER_MESSAGE = 1500  # longest slice of one message that goes into the summary prompt


def _int_or(value, fallback):
    """int(value or 0); `fallback` instead when the value is not a readable integer."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return fallback


def _float_or(value, fallback):
    """float(value or 0); `fallback` instead when the value is not a readable number."""
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return fallback


# How many characters of saved history may seed a brand new thread. Context is actually lost HERE,
# at the seed, more than at the rotation threshold below, and the two interact against intuition:
# raising the threshold makes rotations rarer but each one drops further. Seeding 60,000 characters
# (about 20k tokens) after a 120k threshold keeps one sixth of the thread; after a 1 million
# threshold the same seed keeps one fiftieth.
# Our answer is to leave the threshold at 1 million, so threads are not cut for nothing, and to
# lift this ceiling so a rotation lands softly: 300,000 characters is about 100k tokens, plenty for
# a long work session and a small fraction of the million tokens being let go.
CODEX_BOOTSTRAP_MAX_CHARS = 300_000

# The same kind of ceiling for Antigravity CLI (`agy`). That engine cannot resume a thread, so the
# history pack travels with EVERY turn rather than once per rotation as with Codex or Claude Code.
# At 300,000 characters a turn it eats the Google plan's quota, and on Windows (command line limit
# 32k) it turns into a context file the model has to open; the longer the file, the more often the
# file tool truncates it before the question at the bottom, and the model replies to an older
# question it found in the first half. NAOTA_AGY_BOOTSTRAP_MAX_CHARS sets a different value per
# machine; anything below 20,000 is raised to 20,000.
# Where 45,000 comes from. History and system prompt together have to pass under
# `antigravity_cli._tran_argv()`, whose limit is in BYTES (120,000 on Linux), not characters; for
# a long time these two numbers sat in separate files and disagreed without anyone noticing. Inputs,
# all measured: Vietnamese text in docs/dev averages 1.202 bytes per character (1.21 is used as a
# margin); `build_system_prompt` with the channel block on the sample brain is 46,179 characters
# (33,577 of them CLAUDE.md, the rest the agentic layer, capability index, skill router and an
# 8,412-character channel block). That leaves 120,000 x 0.97 / 1.21 - 48,000 = 48,198 characters
# for history, and 45,000 is the biggest round figure that keeps a margin.
# `test_ba_loi_tran_prompt.py` repeats this sum so the two ceilings cannot silently diverge again.
# Going over the ceiling does not send the prompt straight to a file: `_chon_duong` first tries
# stdin (`duong_prompt_dai`), which is unlimited, and only a machine where no stdin recipe works
# ends up on the costly file route, where the model spends a tool round opening the file. A smaller
# number therefore pays twice on such machines: one tool round saved per turn, and above all a
# shorter file that the file tool truncates less often. That truncation was a real report (half the
# file read, an old question answered); the earlier step from 300,000 to 100,000 had the same cause,
# and 100,000 still triggered it.
# The cost, stated honestly: since `agy` cannot resume, this pack is all it remembers of the chat.
# 45,000 characters covers about 20 to 30 normal turns, and in return it stops answering stale
# questions. `bootstrap_prompt` keeps the NEWEST messages and never trims `summary`, so what drops
# off is the oldest turns, never a random hole in the middle.
# On WINDOWS the argv limit is 30,000 UTF-16 units, which the system prompt alone already exceeds
# whatever this value is. Argv is simply not an option there; stdin is, and `duong_prompt_dai`
# already picks it first. Tuning this number for the Windows argv case would be wasted effort.
_AGY_DEFAULT_CHARS = 45_000
_AGY_FLOOR_CHARS = 20_000
_agy_override = _int_or(os.environ.get('NAOTA_AGY_BOOTSTRAP_MAX_CHARS') or _AGY_DEFAULT_CHARS, None)
AGY_BOOTSTRAP_MAX_CHARS = (
    _AGY_DEFAULT_CHARS if _agy_override is None else max(_AGY_FLOOR_CHARS, _agy_override)
)

# The line that sits between the packed history and the live question in bootstrap_prompt.
# antigravity_cli.cau_hoi_moi_nhat looks for this exact text to recover the real question, which
# is why it is a constant shared by both modules.
CURRENT_REQUEST_MARKER = '[YÊU CẦU HIỆN TẠI]'

# When the part of the history no summary covers is longer than this, the turn compacts it in line,
# before sending, so the old messages end up in the summary rather than vanishing. It happens mostly
# right after a chat moves from a Claude CLI engine (which never writes summaries) to an API engine,
# or before the background compaction got its chance.
SYNC_COMPACT_TAIL = 24

# Threads of subscription engines (Claude Code, Codex): when to start over -------------------
# These engines hold the thread themselves. Naota only passes `--resume <id>` and the engine
# replays the whole transcript on its side, which makes the biggest part of each turn something
# none of Naota's context savings can touch. Phase 8 cut the rules to a few hundred tokens while the
# thread behind them still weighed hundreds of thousands. Seen in practice: 36k on a chat's first
# turn, 191k a few turns on, a 412k peak, against roughly 10.6k for that brain's rules, memory and
# tool descriptions combined (less than 3% of the peak).
# Naota has no way to edit the inside of such a thread. What it can do is stop resuming once the
# thread passes a threshold, open a NEW thread, and seed it from the transcript stored in SQLite
# (codex_bootstrap_prompt below). That costs whatever implicit context the engine had built up, so
# the threshold has to be high enough to catch only threads that are truly oversized.
# The figure of 1 million came from real use and the numbers agree with it. Three consecutive turns
# of one chat read 83k, then 552k (a weather question that sent Codex into a long web search loop),
# then 36k again: a heavy turn is usually heavy because of the work it did, not the length of the
# thread, and the next turn is light again. The first release used 120k, which almost every turn
# crossed, so threads were rotated over and over; each rotation discards the engine's implicit
# context and gains next to nothing. The anti-churn rule below softens that, but softening a
# mistake is worse than not making it.
SUBSCRIPTION_THREAD_MAX_TOKENS = 1_000_000

# How many new messages a chat needs after one rotation before another is allowed. This matters
# more than it seems: most of a subscription engine's input tokens come from its own agent loop, not
# from the thread. One Codex turn calls the model several times and each call resends everything
# gathered so far; the measurements show the model writing only 266 to 1,496 tokens while reading
# 35k to 412k. When a turn is heavy because of its work, rotating cannot help: the next turn is just
# as heavy, rotates again, and every rotation makes Naota drop the engine's implicit context. So the
# chat must first move on by two question and answer pairs.
SUBSCRIPTION_ROTATE_MIN_MSGS = 4


def nen_mach_thue_bao(
    last_input_tokens,
    nguong: int = SUBSCRIPTION_THREAD_MAX_TOKENS,
    msg_count=None,
    rotated_at=None,
    min_msgs: int = SUBSCRIPTION_ROTATE_MIN_MSGS,
) -> bool:
    """Should a subscription engine start a fresh thread now?

    Kept as a separate function because this is a judgement call, not a simple comparison: it
    gives up implicit context to save tokens, so it must be easy to test, tune and explain. Garbage
    input (None, text, negative numbers) always means "not yet", since skipping one rotation is
    better than cutting someone off in the middle of a thought.

    Two conditions together: the last turn went over the token threshold, and the chat has grown by
    enough messages since its previous rotation (see SUBSCRIPTION_ROTATE_MIN_MSGS)."""
    tokens = _int_or(last_input_tokens, None)
    threshold = _int_or(nguong, SUBSCRIPTION_THREAD_MAX_TOKENS)
    if tokens is None or not 0 < threshold < tokens:
        return False
    previous_rotation = _int_or(rotated_at, 0)
    message_total = _int_or(msg_count, None)
    # Never rotated before, or a message count we cannot read: nothing should hold the rotation back.
    if previous_rotation <= 0 or message_total is None:
        return True
    return message_total - previous_rotation >= max(1, int(min_msgs or 1))


def subscription_context_tokens(row, provider):
    """Size of the last request as measured for this provider, falling back to the older per-turn
    total when there is no such measurement."""
    measured = 0
    if row.get('last_context_provider') == provider:
        measured = _int_or(row.get('last_context_input_tokens'), 0)
    return measured if measured > 0 else _int_or(row.get('last_input_tokens'), 0)


def next_turn_rotates(last_input_tokens, msg_count, rotated_at) -> bool:
    """Called as a turn finishes: will the chat's NEXT turn start a new thread?

    Same rule as `nen_mach_thue_bao`, evaluated one message ahead, because the next turn saves the
    owner's message before it decides. claude_warm.prepare_new_thread relies on it to launch the new
    thread's process early, so it may never answer yes when the real rule would answer no: a wrong
    yes closes a process the next turn could have kept using."""
    count_now = _int_or(msg_count, None)
    if count_now is None:
        return False
    return nen_mach_thue_bao(last_input_tokens, msg_count=count_now + 1, rotated_at=rotated_at)


# Starting over once the prompt cache has gone cold (spec 2026-11-naota-nhe-token-spec.md 5.5) ---
# A subscription engine's prompt cache expires roughly an hour after it was last touched. Come back
# to a long chat after a longer pause and the next turn pays the cache WRITE price for the entire
# native thread (system prompt, tool schemas, every earlier turn and every tool result in it) just
# to add one sentence. The spec found this to be Naota's single largest waste: a 200k thread
# rewritten for one question.
# So when the cache has certainly expired and a thread seeded from the saved transcript would be far
# smaller than the native one, Naota drops the native thread and seeds a new one
# (`bootstrap_prompt`), just as the size rule above does. Native threads are mostly tool output and
# agent loops that the transcript leaves out, so the new thread tends to be a fraction of the size
# while every question and answer of the chat survives.
# The price is the tool output the engine was still holding; the model simply reads a file again if
# it needs it. That is why the rule needs a big win (new thread at most half the old one) and fires
# only when the cache is already gone: dropping a WARM thread would throw away a cheap cache read,
# dropping a cold one only avoids an expensive rewrite. Chats that cache_keepwarm.py keeps warm are
# never cold, so they keep their thread.
COLD_CACHE_TTL_S = 3600  # one hour
# Characters per token for the saved transcript, taken low for Vietnamese: guessing the new thread
# too large can only make the rule fire less often, never wrongly.
COLD_CHARS_PER_TOKEN = 2.5
# The fixed load any thread carries regardless of length: system prompt, tool schemas and the
# channel block. Measured at 57,000 to 66,000 tokens on the Claude Code lane (spec section 1); using
# the top of that range keeps the estimate conservative.
COLD_FIXED_TOKENS = 66_000
# Largest share of the old thread the new one may cost; above it the rule does nothing.
COLD_MAX_FRESH_SHARE = 0.5


def _fresh_thread_tokens(transcript_chars: int) -> float:
    """Expected input size of a thread seeded with `transcript_chars` characters of saved chat."""
    seed_chars = min(transcript_chars, CODEX_BOOTSTRAP_MAX_CHARS)
    return COLD_FIXED_TOKENS + seed_chars / COLD_CHARS_PER_TOKEN


def cold_cache_rotates(
    context_tokens,
    idle_seconds,
    transcript_chars,
    msg_count=None,
    rotated_at=None,
    ttl_seconds: int = COLD_CACHE_TTL_S,
) -> bool:
    """Should a subscription thread be reseeded because its prompt cache has expired?

    `context_tokens`: input size of the last request of the previous turn (what the thread really
    weighs). `idle_seconds`: time since the cache was last used (the last reply, or the last
    keep-warm ping). `transcript_chars`: length of the saved user and assistant text a new thread
    would start from. All of them must be present and valid, otherwise the answer is no: cutting a
    live thread by accident is worse than paying for one rewrite. The anti-churn rule of the size
    check applies as well, so a thread rotated a moment ago must progress before rotating again."""
    size = _int_or(context_tokens, None)
    idle = _float_or(idle_seconds, None)
    chars = _int_or(transcript_chars, None)
    ttl = _float_or(ttl_seconds, None)
    if None in (size, idle, chars, ttl):
        return False
    still_warm = idle <= ttl
    if still_warm or min(size, chars, ttl) <= 0:
        return False
    if _fresh_thread_tokens(chars) > size * COLD_MAX_FRESH_SHARE:
        return False
    previous_rotation = _int_or(rotated_at, None)
    message_total = _int_or(msg_count, None)
    if previous_rotation is None or message_total is None or previous_rotation <= 0:
        return True
    return message_total - previous_rotation >= SUBSCRIPTION_ROTATE_MIN_MSGS


def cold_cache_saving(context_tokens, transcript_chars) -> int:
    """Tokens the reseeded thread is expected to save on the turn that rotates (shown in the chat)."""
    chars = _int_or(transcript_chars, None)
    if chars is None:
        return 0
    thread_size = _int_or(context_tokens, None)
    if thread_size is None:
        return 0
    return max(0, int(thread_size - _fresh_thread_tokens(chars)))


SUMMARY_HEADER = (
    '[Tóm tắt phần đầu hội thoại - đã nén để tiết kiệm context. '
    'Coi đây là ký ức về những gì hai bên đã trao đổi trước đó:]\n'
)

_SPEAKING_ROLES = ('user', 'assistant')


def _spoken(messages) -> list:
    """The user and assistant messages that contain text, order unchanged."""
    return [
        entry
        for entry in messages
        if entry.get('role') in _SPEAKING_ROLES and (entry.get('content') or '').strip()
    ]


def _without_leading_replies(messages: list) -> list:
    """Skip assistant messages at the start; Anthropic wants the first non-system message to be
    the user's."""
    first_user = 0
    while first_user < len(messages) and messages[first_user].get('role') == 'assistant':
        first_user += 1
    return messages[first_user:]


def _leading_system_count(messages) -> int:
    """How many messages at the front have the system role."""
    count = 0
    while count < len(messages) and messages[count].get('role') == 'system':
        count += 1
    return count


def _newest_blocks(history: list, room: int) -> tuple:
    """Render messages newest first while they fit in `room` characters.
    Returns (blocks newest first, whether anything older had to be left out)."""
    blocks = []
    for entry in reversed(history):
        tag = 'User' if entry.get('role') == 'user' else 'Naota'
        block = f'\n<{tag}>\n{entry.get("content") or ""}\n</{tag}>\n'
        if len(block) <= room:
            blocks.append(block)
            room -= len(block)
            continue
        if not blocks and room > 300:
            # Even the newest message is too big on its own: keep its tail, where the latest
            # conclusion or state is most likely to be.
            blocks.append('\n[...start of the message left out...]\n' + block[-room:])
        return blocks, True
    return blocks, False


def bootstrap_prompt(
    raw_msgs, current_prompt: str, max_chars: int = CODEX_BOOTSTRAP_MAX_CHARS, summary: str = ''
) -> str:
    """Turn the SQLite transcript into ONE prompt that opens a new conversation thread.

    Every engine with its own thread (Codex, Claude Code) uses it in three situations: an old chat
    that never got a thread id, a rollout missing on this machine, and a thread Naota decided to
    rotate for being too big. As soon as the engine reports the new thread id, the following turns
    resume natively and the transcript is not sent again.

    The NEWEST messages that fit in the character budget are kept; current_prompt is never cut.

    `summary` is the chat's compacted summary of its early part, when there is one. It is placed
    BEFORE the transcript and never trimmed, since a single summary line stands for many turns that
    no longer fit anyway; giving it up for two more raw turns would be a bad deal. Chats on
    subscription engines rarely have one (the background compactor serves API-key engines only),
    in which case this part is empty and nothing differs."""
    history = _spoken(raw_msgs or [])
    recap = str(summary or '').strip()
    if not history:
        return current_prompt
    # The bracketed tags must not change: usage_index.CHAT_RESUME_MARKER and antigravity_cli search
    # for them, and SUMMARY_HEADER is how a stored summary is detected. Only the instruction to the
    # model is written in English (since 2026-11-15).
    intro = (
        '[KHÔI PHỤC NGỮ CẢNH HỘI THOẠI]\n'
        'The parts below are the real history of this same Naota conversation. '
        'Continue the thread; do not treat them as new requests to redo. Every question in the '
        f'history HAS already been answered; answer only the {CURRENT_REQUEST_MARKER} part at the '
        'end.\n'
    )
    if recap:
        intro += SUMMARY_HEADER + recap + '\n'
    outro = f'\n[HẾT LỊCH SỬ]\n\n{CURRENT_REQUEST_MARKER}\n'
    budget = max(1000, int(max_chars)) - len(intro) - len(outro) - len(current_prompt)
    blocks, truncated = _newest_blocks(history, budget)
    notice = '\n[...older history left out...]\n' if truncated else ''
    return ''.join([intro, notice, *reversed(blocks), outro, current_prompt])


# The original name, which many callers still use. Nothing in the function was ever specific to
# Codex, and Claude Code relies on it too, so the main name now describes what it does.
codex_bootstrap_prompt = bootstrap_prompt


def trim_history(messages, max_msgs: int = MAX_HISTORY_MSGS):
    """Keep the leading block of system messages (system prompt, compacted summary) and the last
    max_msgs messages, dropping assistant messages at the start of that tail (see
    _without_leading_replies). The input is never modified: a new list comes back, except when the
    input is already short enough, which is returned as it is."""
    system_count = _leading_system_count(messages) if messages else 0
    if not messages or len(messages) - system_count <= max_msgs:
        return messages
    tail = _without_leading_replies(messages[len(messages) - max_msgs :])
    return messages[:system_count] + tail


def seed_messages(store, conv_sid, raw_msgs):
    """The history that opens one chat turn, where the compacted start is swapped for a system
    message holding its summary. raw_msgs: user and assistant messages, oldest first, empty ones
    already removed."""
    row = store.get_session(conv_sid) or {}
    recap = (row.get('compact_summary') or '').strip()
    summarized = int(row.get('compact_count') or 0)
    if recap and summarized > 0:
        seeded = [{'role': 'system', 'content': SUMMARY_HEADER + recap}] + raw_msgs[summarized:]
    else:
        seeded = raw_msgs
    return seeded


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
    """Build the history for one API-engine turn without ever losing context quietly.

    `head` is the fixed system messages at the front (system prompt, model line). `raw_msgs` is
    the user and assistant history, oldest first, WITHOUT the new user message (the caller appends
    it).

    The result is head + [the compacted summary, when there is one] + the uncompacted tail. The
    old trim_history kept a hard 12 newest messages and cut older ones even when nothing summarised
    them, so long chats, and chats just moved from a Claude CLI engine to an API engine, forgot
    their beginning. Here an old message leaves the payload ONLY once a summary covers it. A tail
    that has grown too long is compacted in line first (one request, a short pause in the turn) so
    its old part joins the summary before sending. That is rare, typically the first API turn after
    a chat that ran on Claude Code."""
    row = store.get_session(conv_sid) or {}
    uncovered = max(0, len(raw_msgs) - int(row.get('compact_count') or 0))
    if uncovered > sync_tail:
        # min_chunk=1: compact whatever old part exists, however small.
        await maybe_compact(
            store, conv_sid, prov, api_key, model, api_stream, keep=keep, min_chunk=1
        )
    return [*head, *seed_messages(store, conv_sid, raw_msgs)]


_LANG_SAMPLE_CLIP = 300


def _language_rule(chunk) -> str:
    """The closing instruction of the summary prompt that fixes its language.

    Every later turn receives the summary, so it has to be written in the user's language. A
    summary in the language of Naota's answers (or of this Vietnamese prompt) would pull an English
    speaker's next replies into Vietnamese. Only User lines are considered, the rule comes last
    (models weigh the end of a prompt most), and it quotes the user's newest typed words."""
    # Idea taken from Hermes Agent (MIT, Nous Research), agent/context_compressor.py
    user_texts = [str(m.get('content') or '').strip() for m in chunk if m.get('role') == 'user']
    user_texts = [text for text in user_texts if text]
    # Text the app prefixes to a message (open file, channel note) starts with "[" and is not the
    # user's own writing; it is used only when there is nothing else.
    written = [text for text in user_texts if not text.startswith('[')] or user_texts
    if not written:
        return (
            'NGÔN NGỮ: đoạn này không có lời User. Viết tóm tắt bằng ngôn ngữ chủ đạo của đoạn hội '
            'thoại, không dịch.'
        )
    sample = written[-1][:_LANG_SAMPLE_CLIP]
    return (
        "NGÔN NGỮ (bắt buộc): viết tóm tắt bằng ĐÚNG ngôn ngữ của các dòng 'User:', KHÔNG theo "
        "ngôn ngữ của các dòng 'Naota:', của tóm tắt cũ hay của chính hướng dẫn này. Giữ nguyên, "
        'không dịch: tên riêng, đường dẫn, tên công cụ, code. Lời User gần nhất để đối chiếu ngôn '
        f'ngữ:\n<<<\n{sample}\n>>>'
    )


def _transcript_line(message) -> str:
    body = message.get('content') or ''
    if len(body) > _CLIP_PER_MESSAGE:
        body = body[:_CLIP_PER_MESSAGE] + ' (...)'
    label = 'User: ' if message.get('role') == 'user' else 'Naota: '
    return label + body


async def _summarize(old, chunk, prov, api_key, model, api_stream):
    """Have the provider merge `old` (the earlier summary, maybe empty) with `chunk` (user and
    assistant messages) into one new summary, stripped and cut to MAX_SUMMARY_CHARS.
    Gives '' when the provider errors or returns nothing; the caller decides what to do then."""
    excerpt = '\n\n'.join(_transcript_line(message) for message in chunk)
    instruction = (
        'Bạn đang nén lịch sử hội thoại giữa User và trợ lý Naota để tiết kiệm context.\n\n'
        f'TÓM TẮT HIỆN CÓ (các phần trước đó nữa):\n{old or "(chưa có)"}\n\n'
        f'ĐOẠN HỘI THOẠI MỚI CẦN GỘP THÊM:\n{excerpt}\n\n'
        'Viết TÓM TẮT MỚI gộp cả hai (tối đa ~350 từ), giữ lại: chủ đề chính, quyết định đã chốt, '
        'con số/tên riêng/đường dẫn quan trọng, việc đang dang dở, sở thích hay yêu cầu User đã '
        "nêu. Bỏ chào hỏi xã giao. Viết gọn dạng gạch đầu dòng '- '. CHỈ in tóm tắt, không mở "
        f'bài.\n\n{_language_rule(chunk)}'
    )
    collected = []
    async for event in api_stream(
        prov, api_key, model, [{'role': 'user', 'content': instruction}], 'off'
    ):
        event_type = event.get('type')
        if event_type == 'text':
            collected.append(event.get('content') or '')
        elif event_type == 'error':
            print(f'[compact] provider lỗi: {event.get("content")}', file=sys.stderr)
            return ''
    return ''.join(collected).strip()[:MAX_SUMMARY_CHARS]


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
    """Background step after a chat turn: merge the old history that is about to fall out of the
    window into compact_summary. api_stream is main._api_stream, passed in so tests run offline.
    Returns True when a summary was stored. Nothing here may break the chat turn: errors are logged
    and swallowed, and the next turn can still fall back to trimming."""
    try:
        history = _spoken(store.get_messages(conv_sid))
        row = store.get_session(conv_sid) or {}
        summarized = int(row.get('compact_count') or 0)
        earlier = (row.get('compact_summary') or '').strip()
        window_start = len(history) - keep
        if window_start - summarized < min_chunk:
            return False
        merged = await _summarize(
            earlier, history[summarized:window_start], prov, api_key, model, api_stream
        )
        if merged:
            store.set_compact(conv_sid, merged, window_start)
        return bool(merged)
    except Exception as error:
        print(f'[compact] {type(error).__name__}: {error}', file=sys.stderr)
        return False


def _split_mem(msgs):
    """Break an IN-MEMORY history into (head, prev_summary, convo).
    head: the FIXED system messages at the front (system prompt, model line). prev_summary: the
    text of an earlier compacted-summary system message without its SUMMARY_HEADER, or "". convo:
    the user and assistant messages that have content, oldest first.
    A system message counts as a summary when its text begins with SUMMARY_HEADER."""
    fixed, earlier = [], ''
    system_count = _leading_system_count(msgs)
    for entry in msgs[:system_count]:
        text = entry.get('content') or ''
        if text.startswith(SUMMARY_HEADER):
            earlier = text[len(SUMMARY_HEADER) :].strip()
            continue
        fixed.append(entry)
    return fixed, earlier, _spoken(msgs[system_count:])


async def compact_mem(
    msgs,
    prov,
    api_key,
    model,
    api_stream,
    keep: int = MAX_HISTORY_MSGS,
    min_chunk: int = MIN_CHUNK,
):
    """Compact a history kept IN MEMORY, for Telegram chats (they hold sess['or'] in RAM instead of
    rebuilding it from SQLite on every turn as the dashboard does). Rather than a hard
    trim_history, the old part leaving the window is SUMMARISED together with the earlier summary
    and placed as a system message right after the head, instead of being CUT without a word. A
    long Telegram chat, or one just moved from a Claude engine to an API engine, therefore keeps
    its early memory (the same bug the dashboard had).

    Input and output share one shape: [fixed system...] (+ [earlier summary system]) +
    user/assistant... A NEW list is always returned. When the old part is too small for a summary
    request the history is returned unchanged (as a copy); when the summary fails (provider error)
    trim_history takes over so the payload stays bounded."""
    try:
        fixed, earlier, convo = _split_mem(msgs)
        window_start = len(convo) - keep
        if window_start < min_chunk:
            return list(msgs)
        merged = await _summarize(earlier, convo[:window_start], prov, api_key, model, api_stream)
        if merged:
            summary_msg = {'role': 'system', 'content': SUMMARY_HEADER + merged}
            return [*fixed, summary_msg, *_without_leading_replies(convo[window_start:])]
    except Exception as error:
        print(f'[compact_mem] {type(error).__name__}: {error}', file=sys.stderr)
    return trim_history(msgs, keep)
