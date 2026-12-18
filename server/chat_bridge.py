"""Naota Gate chat tools: let an outside AI (ChatGPT, Claude...) work inside the owner's Naota chats.

Why this exists
---------------
Through the Gate package an outside AI reaches Naota's tools over MCP. Before this module the only
way for it to get work done was `naota_task`, which drops a card on the Kanban board and runs in
the background. The owner reported (02/11) that he could not tell whether such work was running,
stuck or finished, and that Naota learned nothing from it: self-learning only reads the chat, and
none of that exchange ever passed through the chat.

So the Gate gets chat tools: find a conversation, read it, POST a message into it and wait for the
reply. A posted message travels the exact path of the web chat (`main._chat_socket`) through a
throwaway socket, so the turn is indistinguishable from the owner typing: it streams to every open
tab, has a Stop button, is stored with the session, lands in `memory/conversations` and in the
learning queue. There is deliberately no second chat loop.

Boundaries
----------
- These tools exist only at the Gate door (`mcp_hub.tra_loi_jsonrpc(gate=...)`), never in Naota's
  own tool list: Naota messaging its own chats would be a loop, not a feature.
- Sending requires Full access. A chat turn runs with the owner's rights, so letting a Read-only
  or Draft door send would sidestep that very level.
- Only OWNER chats (the main chat and partner chats) are touched. Customer chats (dedicated bots)
  and team sessions are neither read nor written.
- A posted message starts with a `[GỬI QUA NAOTA GATE: <source>...]` block, the same convention as
  other context blocks: the model knows where it came from and the dashboard strips the block and
  shows a "from ChatGPT" badge instead.

Notes
-----
Owner, 02/11: whatever chat he uses elsewhere should leave its context in Naota. Naota cannot read
ChatGPT's or Claude's history (they only pass what they choose to put in a tool call), so
`naota_chat_note` lets the outside AI record what matters: what was asked, what was settled and
why. A note runs no Naota turn and spends no model quota, yet it is saved through the normal turn
path (`main._persist_turn`): History, `memory/conversations`, self-learning. Each outside chat gets
its own "From ChatGPT: <name>" conversation, unless the AI passes the `id` of an existing one.

Model, effort and finishing notices (owner, 14/11/2026)
-------------------------------------------------------
1. The outside AI may change model and effort in the same instruction. `naota_chat_send` takes
   `model` and `effort` and PINS both on that conversation exactly like the chat's model bar and
   Effort chip: the chip shows it, later messages keep it, the owner can switch back, and
   `default` returns to the settings. `naota_chat_models` lists the connected cards' models, the
   effort scale and what the conversation currently runs on. Effort used to apply to a single
   message because it belonged to the whole model card; since 25/11/2026 every chat has its own
   (`pinned_reasoning`), and a one-message effort left the chip on the old level, which looked to
   the owner as if the change was ignored.
2. Long jobs outlive the outside AI's patience, and neither ChatGPT nor Claude can be woken up by
   another machine (no official way as of 11/2026). What Naota can do:
   - every message sent through the Gate is booked (`SO_VIEC`), and the booking is cleared once
     the outside AI has read the answer;
   - if a turn ends and the answer is still unread `CHO_DOC_S` seconds later (the AI gave up
     waiting), Naota rings the bell, which reaches the phone, with the sentence the owner can say
     to ChatGPT;
   - `naota_chat_updates` returns every unread job of that AI, so "check Naota results" also works
     in a brand-new outside chat that no longer has `after_id`;
   - `naota_chat_result` tells the AI to keep waiting within the same reply (about ten minutes or
     more) rather than giving up after one call.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
import unicodedata
from typing import Any, Callable, Dict, List, Optional

import localefmt
from config import STATE_DIR

KHOI_GATE = '[GỬI QUA NAOTA GATE:'
MAX_TIN = 7000  # steer_inbox.MAX_CHARS is 8000; the rest is room for the source block
MAX_MESSAGE_CHARS = 4000  # per message when a conversation is read back
MAX_REPLY_CHARS = 14000  # total text handed to the outside AI in one call
# How long one Gate call waits for Naota. Most MCP HTTP clients abandon a call near 60 s, hence the
# 50 s ceiling. The default went from 25 to 45 so a long task needs half as many polls.
DEFAULT_WAIT_S = 45
MAX_WAIT_S = 50
_SOURCE_IN_BLOCK = re.compile(r'^\s*\[GỬI QUA NAOTA GATE: ([^.\]\n]{1,40})')
MAX_NOTE_FIELD = 4000
# Note conversations: {"<source>|<folded chat title>[|<brain>]": session id}.
SO_GHI_CHEP = STATE_DIR / 'gate-notes.json'
# Jobs an outside AI sent whose answer it has not read yet (see `_save_jobs`).
SO_VIEC = STATE_DIR / 'gate-jobs.json'
MAX_BELL_ANSWER = 500  # answer excerpt inside a bell notice
MAX_MODELS_PER_CARD = 40  # OpenRouter alone has hundreds; naota_chat_models filters with `query`
# Seconds after a finished turn before an unread answer rings the bell: by then the AI stopped polling.
CHO_DOC_S = 60
JOB_KEEP_S = 7 * 24 * 3600
MAX_JOBS = 100
# How long the outside AI is told to keep waiting in the same reply before telling the owner that
# Naota will report back. Only advice (a client may stop earlier, and unread results now ride on its
# next call anyway), so a generous 20 minutes costs nothing.
ADVISED_WAIT_S = 1200
# Effort words from elsewhere: Claude Code / Codex call Naota's "ultra" level "max". Vietnamese
# words come from the owner's own phrasing, copied over by the outside AI.
_EFFORT_ALIASES = {
    'max': 'ultra',
    'maximum': 'ultra',
    'none': 'off',
    'minimal': 'low',
    'med': 'medium',
    'tat': 'off',
    'thap': 'low',
    'vua': 'medium',
    'trung binh': 'medium',
    'cao': 'high',
    'rat cao': 'xhigh',
    'toi da': 'ultra',
}
_FOLLOW_WORDS = {'default', 'main', 'auto', 'mac dinh', 'theo mac dinh'}
# effort value meaning: remove the chat's pin, follow its settings again (assistant, Core or card).
FOLLOW_SETTINGS = 'default'

# Callbacks main registers at import time through `gan`. Looked up on every use, never cached,
# because tests replace `main._CHAT_RUNTIME` after importing.
_HOST: Dict[str, Callable] = {}


def gan(
    run_socket: Callable,
    runtime: Callable,
    save_turn: Optional[Callable] = None,
    *,
    models: Optional[Callable] = None,
    ghim: Optional[Callable] = None,
    model_cua: Optional[Callable] = None,
    bao: Optional[Callable] = None,
    base_url: Optional[Callable] = None,
    pin_effort: Optional[Callable] = None,
) -> None:
    """Register main's hooks (called once).

    run_socket(ws): the web chat's receive loop. runtime(): returns `_CHAT_RUNTIME`.
    save_turn(sid, brain, user_text, reply) (async): stores a turn whose reply already exists
    through the normal turn path (History, log, learning) and returns the reply's message id.
    models(): models of the connected cards. ghim(sid, provider, model) (async): pin a model on a
    chat like its model bar. pin_effort(sid, level) (async): pin effort like the Effort chip, ''
    to follow the settings again. model_cua(sid): the model and effort that chat runs on.
    bao(sid, brain, text, label, dedup) (async): drop a notice in the bell (pushed to the phone).
    base_url(): this Naota's public address, when known.
    """
    _HOST['chay'] = run_socket
    _HOST['runtime'] = runtime
    if save_turn is not None:
        _HOST['luu'] = save_turn
    optional = {
        'models': models,
        'ghim': ghim,
        'model_cua': model_cua,
        'bao': bao,
        'base_url': base_url,
        'pin_effort': pin_effort,
    }
    _HOST.update({key: fn for key, fn in optional.items() if fn is not None})


def _store():
    import sessions

    return sessions.get_store()


def _runtime():
    return _HOST['runtime']()


# ---------------------------------------------------------------------- source and header block


def ten_nguon(gia_tri: Any) -> str:
    """Sender name made safe for the block: one line, at most 40 chars, no brackets or dots."""
    cleaned = re.sub(r'[\[\]\r\n.]', ' ', str(gia_tri or '')).strip()
    cleaned = re.sub(r'\s+', ' ', cleaned)[:40].strip()
    return cleaned if cleaned else 'AI'


def khoi(nguon: str) -> str:
    """Header block of a message the outside AI posts as an instruction."""
    name = ten_nguon(nguon)
    return (
        f'{KHOI_GATE} {name}. Chủ trao đổi với {name} rồi nhờ {name} gửi tin này vào hội thoại. '
        'Làm như chủ vừa gõ và trả lời ngay tại đây.]\n\n'
    )


def khoi_ghi_chep(nguon: str) -> str:
    """Header block of a note.

    Same prefix as `khoi`, so the dashboard strips it and shows the source badge, but it tells the
    model the text is context to remember, not work to do.
    """
    name = ten_nguon(nguon)
    return (
        f'{KHOI_GATE} {name}. Ghi chép từ cuộc chat của chủ trên {name}, để Naota nắm ngữ cảnh '
        'và nhớ quyết định của chủ; không phải yêu cầu làm việc.]\n\n'
    )


def nguon_cua(noi_dung: str) -> str:
    """Source name when the message came through the Gate, '' when the owner typed it."""
    found = _SOURCE_IN_BLOCK.match(str(noi_dung or ''))
    return found.group(1).strip() if found else ''


# ------------------------------------------------------------------------------------- channels


def doc_duoc(kenh: Any) -> bool:
    """Owner chats can be read; customer chats and team sessions cannot."""
    return not str(kenh or '').startswith(('bot:', 'team:', 'teammate:'))


def gui_duoc(kenh: Any) -> bool:
    """Writable chats: the main chat and partner chats, the two places a typed turn runs the web loop."""
    channel = str(kenh or 'web')
    return channel.startswith('agent:') or channel in ('web', '')


# -------------------------------------------------------------------------------------- helpers


def _fold(text: str) -> str:
    """Accent-free, lower case, single spaces: "Viết Web" and "viet web" fold to the same key."""
    plain = str(text or '').replace('đ', 'd').replace('Đ', 'D')
    decomposed = unicodedata.normalize('NFD', plain)
    no_marks = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    return re.sub(r'\s+', ' ', no_marks.lower()).strip()


def _gio(ts: Any) -> str:
    """Message time in the owner's timezone from Settings; a VPS clock usually runs on UTC."""
    return localefmt.format_ts(ts, '%Y-%m-%d %H:%M')


def _visible_text(message: dict) -> str:
    """Message text as the owner sees it, with context and control blocks removed."""
    import share_render

    content = message.get('content') or ''
    if message.get('role') == 'user':
        return share_render.chu_nguoi_go(content)
    return share_render.chu_naota_hien(content)


def _clip(text: str, limit: int) -> str:
    text = str(text or '')
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + ' …'


def _dang_chay(sid: str) -> bool:
    """True while a chat turn is running in that conversation."""
    try:
        return bool(_runtime().get_job(sid))
    except Exception:
        return False


def _chat_card(row: dict, names: Optional[Dict[str, str]] = None) -> dict:
    """A conversation as the Gate lists it.

    Each entry names its brain so the outside AI writes into the brain the owner means; `names`
    caches brain labels for the duration of one listing.
    """
    names = {} if names is None else names
    brain_key = str(row.get('brain') or 'brain')
    if brain_key not in names:
        names[brain_key] = _brain_name(brain_key)
    sid = row.get('id') or row.get('session_id')
    return {
        'id': sid,
        'title': row.get('title') or '',
        'updated': _gio(row.get('updated_at')),
        'channel': row.get('channel') or 'web',
        'messages': int(row.get('msg_count') or 0),
        'brain': names[brain_key],
        'running': _dang_chay(str(sid or '')),
    }


# ------------------------------------------------------------------------------ model and effort


def _model_key(text: str) -> str:
    """'Opus 5.5', 'opus-5-5' and 'claude_opus_5.5' reduce to comparable hyphenated forms."""
    return re.sub(r'[\s._:]+', '-', _fold(text)).strip('-')


def muc_effort() -> tuple:
    import engine

    return tuple(engine.REASONING_LEVELS)


def chuan_effort(v: Any) -> Optional[str]:
    """Normalise an effort request.

    Returns '' (no change), a level on Naota's scale, FOLLOW_SETTINGS (drop the pin), or None when
    the word is not recognised. Other vendors' names ("max") and a few Vietnamese words ("cao") are
    accepted because the outside AI tends to copy the owner's wording.
    """
    word = _fold(v)
    if not word:
        return ''
    if word in _FOLLOW_WORDS:
        return FOLLOW_SETTINGS
    level = _EFFORT_ALIASES.get(word, word)
    return level if level in muc_effort() else None


def _exact_prefixed(query: str, cards: List[dict]) -> Optional[dict]:
    """Match the "<provider>/<model>" form; a bare "<provider>/" picks that card's default model."""
    lowered = query.lower()
    for card in cards:
        prefix = str(card.get('provider') or '').lower() + '/'
        if not lowered.startswith(prefix):
            continue
        wanted = query[len(prefix) :].strip()
        if not wanted:
            return {'ok': True, 'provider': card['provider'], 'model': ''}
        for model in card.get('models') or []:
            if model.lower() == wanted.lower():
                return {'ok': True, 'provider': card['provider'], 'model': model}
    return None


def _model_candidates(query: str, cards: List[dict]) -> list:
    """(card, model) pairs for a query, from the strictest rule that finds anything."""
    lowered = query.lower()
    hits = [(c, m) for c in cards for m in (c.get('models') or []) if m.lower() == lowered]
    if hits:
        return hits
    folded = _fold(query)
    hits = [
        (c, '')
        for c in cards
        if lowered == str(c.get('provider') or '').lower() or folded == _fold(c.get('name'))
    ]
    if hits:
        return hits
    key = _model_key(query)
    if not key:
        return []
    hits = [(c, m) for c in cards for m in (c.get('models') or []) if key in _model_key(m)]
    hits += [(c, '') for c in cards if key in _model_key(c.get('name') or '')]
    # "gpt 5.5" means gpt-5.5 and not gpt-5.5-codex: a whole match after folding beats a partial one.
    whole = [(c, m) for c, m in hits if m and _model_key(m) == key]
    return whole if len(whole) == 1 else hits


def _describe_candidate(card: dict, model: str) -> str:
    if not model:
        label = card.get('name') or card['provider']
        return f'{card["provider"]} ({label}, its default model)'
    suffix = f' ({card.get("name")})' if card.get('name') else ''
    return f'{card["provider"]}/{model}{suffix}'


def chon_model(q: Any, ds: List[dict]) -> dict:
    """Resolve the outside AI's model request against `models()["providers"]`.

    Each card is {provider, name, models}. Returns {"ok": True, "provider", "model"} (empty
    provider = unpin and follow the main model; empty model = the card's default) or
    {"ok": False, "error"}. Rules in order: "default", exact "<provider>/<model>", exact model id,
    card name, partial match. Several matches are never guessed, as with the chat's `/model`
    command: the same id often sits on a plan card and an API key card, and a wrong guess swaps the
    brain (and may start costing money).
    """
    query = str(q or '').strip()
    if not query:
        return {'ok': False, 'error': 'model is empty'}
    if _fold(query) in _FOLLOW_WORDS:
        return {'ok': True, 'provider': '', 'model': ''}
    direct = _exact_prefixed(query, ds)
    if direct:
        return direct
    candidates = _model_candidates(query, ds)
    if len(candidates) == 1:
        card, model = candidates[0]
        return {'ok': True, 'provider': card['provider'], 'model': model}
    if not candidates:
        return {
            'ok': False,
            'error': f"no connected model matches '{query}'. Call naota_chat_models to see the choices.",
        }
    listed = '; '.join(_describe_candidate(card, model) for card, model in candidates[:10])
    return {
        'ok': False,
        'error': f"several connected models match '{query}': {listed}"
        '. Pass one of them exactly as model (the part before the space).',
    }


_MODELS_HOW = (
    "Pass model to naota_chat_send as '<provider>/<model id>', a model id only one card has, a "
    "provider for its default model, or 'default' to follow Naota's main model. The model stays "
    "pinned on that conversation, as if the owner picked it in the chat's model bar. effort stays "
    "pinned on that conversation the same way, as the chat's Effort chip does; 'ultra' is the "
    "engine's maximum, 'default' follows the chat's settings again."
)


def ds_model(sid: str = '', q: str = '') -> dict:
    """Connected cards' models (filtered by `q`), the effort scale, and conversation `sid`'s current pair."""
    if 'models' not in _HOST:
        return {'ok': False, 'error': 'the model list is not ready'}
    listing = _HOST['models']()
    key = _model_key(q)
    cards = []
    for card in listing.get('providers') or []:
        matching = [m for m in card.get('models') or [] if not key or key in _model_key(m)]
        card_named = key in _model_key(card.get('name') or '') or key in _model_key(
            card['provider']
        )
        if key and not matching and not card_named:
            continue
        entry = {
            'provider': card['provider'],
            'name': card.get('name') or card['provider'],
            'models': matching[:MAX_MODELS_PER_CARD],
        }
        hidden = len(matching) - MAX_MODELS_PER_CARD
        if hidden > 0:
            entry['more_models'] = hidden
        cards.append(entry)
    result = {
        'ok': True,
        'providers': cards,
        'main': listing.get('main') or {},
        'efforts': list(muc_effort()),
        'how': _MODELS_HOW,
    }
    if not sid:
        return result
    row = _store().get_session(str(sid)) or {}
    if not row or not doc_duoc(row.get('channel')):
        return {'ok': False, 'error': 'conversation not found'}
    if 'model_cua' in _HOST:
        result['chat'] = {
            'id': row['id'],
            'title': row.get('title') or '',
            **_HOST['model_cua'](row['id']),
        }
    return result


# ------------------------------------------------------------------- jobs sent by an outside AI
# One entry per Gate message: {ma, sid, after_id, nguon, title, brain, gui, doc?, bao?} (the keys
# are the on-disk format). Reading the answer (naota_chat_result done, or naota_chat_updates)
# marks it `doc`. An entry still unread after its turn means the AI stopped waiting: the bell tells
# the owner and naota_chat_updates hands it over the next time it is asked.

_notice_pending: set = set()


def _load_jobs() -> List[dict]:
    try:
        stored = json.loads(SO_VIEC.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    if not isinstance(stored, list):
        return []
    return [job for job in stored if isinstance(job, dict) and job.get('sid')]


def _save_jobs(jobs: List[dict]) -> None:
    """Persist the book, dropping read entries, entries older than a week and the oldest past MAX_JOBS."""
    cutoff = time.time() - JOB_KEEP_S
    kept = [job for job in jobs if not job.get('doc') and float(job.get('gui') or 0) > cutoff]
    SO_VIEC.parent.mkdir(parents=True, exist_ok=True)
    staging = SO_VIEC.with_suffix('.json.tmp')
    staging.write_text(json.dumps(kept[-MAX_JOBS:], ensure_ascii=False, indent=1), encoding='utf-8')
    staging.replace(SO_VIEC)


def _them_viec(row: dict, after_id: int, nguon: str) -> str:
    """Book a job and return its key, so it can be dropped again if Naota refuses the message."""
    jobs = _load_jobs()
    key = f'{time.time():.6f}-{len(jobs)}'
    jobs.append(
        {
            'ma': key,
            'sid': row['id'],
            'after_id': int(after_id or 0),
            'nguon': ten_nguon(nguon),
            'title': row.get('title') or '',
            'brain': row.get('brain') or 'brain',
            'gui': time.time(),
        }
    )
    _save_jobs(jobs)
    return key


def _drop_job(key: str) -> None:
    jobs = _load_jobs()
    for job in jobs:
        if job.get('ma') == key:
            job['doc'] = True
    _save_jobs(jobs)


def _da_doc(sid: str, after_id: int) -> None:
    """The outside AI now has every reply after message `after_id`: jobs sent from there on are read."""
    jobs = _load_jobs()
    floor = int(after_id or 0)
    touched = [j for j in jobs if j['sid'] == sid and int(j.get('after_id') or 0) >= floor]
    for job in touched:
        job['doc'] = True
    if touched:
        _save_jobs(jobs)


def co_viec(sid: str) -> bool:
    """True when an outside AI's job in this chat is still unread (main asks to avoid ringing twice)."""
    return any(job['sid'] == sid and not job.get('doc') for job in _load_jobs())


def _replies_after(st, sid: str, after_id: int) -> str:
    floor = int(after_id or 0)
    replies = [
        _visible_text(m)
        for m in st.get_messages(sid)
        if m.get('role') == 'assistant' and int(m.get('id') or 0) > floor
    ]
    return '\n\n'.join(text for text in replies if text.strip())


def noi_dung_bao(nguon: str, ten: str, tra_loi: str) -> str:
    """Bell text for a job that finished while nobody waited. Line one is the phone notification title."""
    name = ten_nguon(nguon)
    heading = localefmt.chu(
        f'Naota đã xong việc {name} giao: {ten}', f'Naota finished the task from {name}: {ten}'
    )
    advice = localefmt.chu(
        f'{name} không tự đọc được. Mở {name} và nhắn: "xem kết quả Naota".',
        f'{name} cannot pick this up by itself. Open {name} and say: "check Naota results".',
    )
    return f'{heading}\n\n{_clip(tra_loi.strip(), MAX_BELL_ANSWER)}\n\n{advice}'


def luot_xong(sid: str) -> None:
    """Called by main when a chat turn ends.

    If an outside AI's job here is unread, wait CHO_DOC_S seconds (a pending naota_chat_result may
    still collect it) and only then ring. Never blocks: the wait runs as a background task.
    """
    if sid in _notice_pending or 'bao' not in _HOST or not co_viec(sid):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _notice_pending.add(sid)
    loop.create_task(_notify_when_unread(sid))


async def _notify_when_unread(sid: str) -> None:
    try:
        await asyncio.sleep(CHO_DOC_S)
        if _dang_chay(sid):
            return  # a queued follow-up message is running; its own end calls us again
        jobs = _load_jobs()
        waiting = [j for j in jobs if j['sid'] == sid and not j.get('doc') and not j.get('bao')]
        if not waiting:
            return
        st = _store()
        since = min(int(j.get('after_id') or 0) for j in waiting)
        answer = _replies_after(st, sid, since) if st.get_session(sid) else ''
        # Mark before ringing: one notice only, even if the bell fails. The book still keeps the
        # entries for naota_chat_updates.
        for job in waiting:
            job['bao'] = True
        _save_jobs(jobs)
        if not answer.strip():
            return  # stopped or failed: the owner saw it in the chat, no bell for an empty reply
        latest = waiting[-1]
        source = latest.get('nguon') or 'AI'
        await _HOST['bao'](
            sid,
            latest.get('brain') or 'brain',
            noi_dung_bao(source, latest.get('title') or '', answer),
            localefmt.chu(f'Việc {source} giao đã xong', f'Task from {source} done'),
            f'gate:{sid}:{since}',
        )
    except Exception as e:  # noqa: BLE001 - background task: report and carry on
        print(f'[gate notice] {type(e).__name__}: {e}', file=sys.stderr)
    finally:
        _notice_pending.discard(sid)


def _answered(st, sid: str, jobs: List[dict]) -> bool:
    """True when every job in this chat has a Naota reply after its own message.

    False in the short gap between a turn and the turn of a queued message (the reason `ket_qua`
    looks twice), and after a turn that failed.
    """
    reply_ids = [
        int(m.get('id') or 0)
        for m in st.get_messages(sid)
        if m.get('role') == 'assistant' and _visible_text(m).strip()
    ]
    if not reply_ids:
        return False
    newest = max(reply_ids)
    return all(newest > int(job.get('after_id') or 0) for job in jobs)


def _unread_items(
    source: str,
    *,
    include_running: bool,
    answer_chars: int,
    max_items: int = 0,
    only_answered: bool = False,
) -> List[dict]:
    """Unread work `source` sent, one item per conversation.

    A finished chat carries its answer (cut to `answer_chars`) and is marked read; a running one
    reports how long it has been going and stays unread. With `max_items` > 0 the scan stops after
    that many items and the rest stay unread for a later call: nothing is ever marked read unseen.
    `only_answered` skips (and leaves unread) a chat until each of its jobs has a reply.
    """
    name = ten_nguon(source)
    jobs = _load_jobs()
    per_chat: Dict[str, List[dict]] = {}
    for job in jobs:
        if job.get('nguon') == name and not job.get('doc'):
            per_chat.setdefault(job['sid'], []).append(job)
    if not per_chat:
        return []
    st = _store()
    items: List[dict] = []
    used_chars = 0
    now = time.time()
    dirty = False
    for sid, chat_jobs in per_chat.items():
        if max_items and len(items) >= max_items:
            break
        row = st.get_session(sid)
        if not row:
            for job in chat_jobs:
                job['doc'] = True  # the owner deleted that conversation
            dirty = True
            continue
        since = min(int(job.get('after_id') or 0) for job in chat_jobs)
        first_sent = min(float(job.get('gui') or 0) for job in chat_jobs)
        item = {
            'id': sid,
            'title': row.get('title') or '',
            'after_id': since,
            'tasks': len(chat_jobs),
            'sent': _gio(first_sent),
        }
        if _dang_chay(sid):
            if not include_running:
                continue
            started = min(float(job.get('gui') or now) for job in chat_jobs)
            item.update(status='running', working_for_s=int(now - started))
            items.append(item)
            continue
        if used_chars >= MAX_REPLY_CHARS or (only_answered and not _answered(st, sid, chat_jobs)):
            continue  # kept for a later call: only what was handed over counts as read
        budget = max(500, min(answer_chars, MAX_REPLY_CHARS - used_chars))
        answer = _clip(_replies_after(st, sid, since), budget)
        used_chars += len(answer)
        item.update(status='done' if answer.strip() else 'no_answer', answer=answer)
        for job in chat_jobs:
            job['doc'] = True
        dirty = True
        items.append(item)
    if dirty:
        _save_jobs(jobs)
    return items


def cap_nhat(nguon: str) -> dict:
    """Every job `nguon` sent and has not read: finished ones with their answer (now read), running ones with their age."""
    items = _unread_items(nguon, include_running=True, answer_chars=MAX_MESSAGE_CHARS)
    if items:
        return {'ok': True, 'items': items}
    return {
        'ok': True,
        'items': [],
        'hint': 'Nothing new: you have read the result of every task you sent.',
    }


# ChatGPT gives up polling naota_chat_result after roughly ten minutes, so a long job used to finish
# unseen until the owner typed "check Naota results". Now any later Gate call, whatever the tool,
# carries the finished results that AI has not read, so they reach it the next time it calls.
UNREAD_MAX_ITEMS = 3
UNREAD_PREVIEW_CHARS = 600
UNREAD_HINT = (
    'Naota finished work you sent earlier and you have not read it yet. Tell the owner about it '
    'first. For the full answer call naota_chat_result with that id and after_id.'
)
UNREAD_SKIP_TOOLS = {'naota_chat_updates'}  # that tool already returns them in full


def unread_results(source: str) -> Optional[dict]:
    """Compact digest of finished, unread Gate work of `source`, or None.

    Small enough to ride on any Gate tool result. Handed over once: the items are marked read, and
    the full answer remains one naota_chat_result call away. Never raises.
    """
    if not source:
        return None
    try:
        items = _unread_items(
            source,
            include_running=False,
            answer_chars=UNREAD_PREVIEW_CHARS,
            max_items=UNREAD_MAX_ITEMS,
            only_answered=True,
        )
    except Exception as e:  # noqa: BLE001 - an add-on must never break the call it rides on
        print(f'[gate unread] {type(e).__name__}: {e}', file=sys.stderr)
        return None
    if not items:
        return None
    for item in items:
        item['preview'] = item.pop('answer', '')
    return {'items': items, 'hint': UNREAD_HINT}


def attach_unread(tool: str, result: str, source: str) -> str:
    """Add `unread_results` to a Gate tool's result.

    A JSON object result gets it as a key; anything else gets one tagged line appended, so an
    `ERROR:` result keeps its prefix.
    """
    if tool in UNREAD_SKIP_TOOLS:
        return result
    extra = unread_results(source)
    if not extra:
        return result
    if result.startswith('{'):
        try:
            parsed = json.loads(result)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            parsed['unread_results'] = extra
            return json.dumps(parsed, ensure_ascii=False)
    return result + '\n\n[unread_results] ' + json.dumps(extra, ensure_ascii=False)


# ------------------------------------------------------------------------ find, read, send, wait


def tim(q: str = '', limit: int = 10, brain: Optional[dict] = None) -> dict:
    """Find conversations by TITLE first (every word, accents ignored), then by message content.

    Without a query, the latest chats are listed. `brain` (from gate_brain.resolve) limits the
    search to that brain.
    """
    st = _store()
    limit = max(1, min(int(limit or 10), 30))
    query = str(q or '').strip()
    labels: Dict[str, str] = {}

    def in_brain(row: dict) -> bool:
        if not brain:
            return True
        import gate_brain

        return gate_brain.same_brain(row.get('brain') or 'brain', brain['path'])

    if not query:
        recent = st.list_sessions(limit=400 if brain else limit)
        matching = [row for row in recent if in_brain(row)][:limit]
        return {'ok': True, 'results': [_chat_card(row, labels) for row in matching]}

    words = _fold(query).split()
    found: List[dict] = []
    taken: set = set()
    for row in st.list_sessions(limit=400, channel='*'):
        if not (doc_duoc(row.get('channel')) and in_brain(row)):
            continue
        title = _fold(row.get('title') or '')
        if words and all(word in title for word in words):
            found.append(_chat_card(row, labels))
            taken.add(row['id'])
    try:
        content_hits = st.search(query, limit=40)
    except Exception:
        content_hits = []
    for hit in content_hits:
        sid = hit.get('session_id')
        if not sid or sid in taken or len(found) >= limit:
            continue
        row = st.get_session(sid) or {}
        if not row or not doc_duoc(row.get('channel')) or not in_brain(row):
            continue
        card = _chat_card(row, labels)
        snippet = re.sub(r'\s+', ' ', str(hit.get('snippet') or ''))
        card['match'] = _clip(snippet, 160)
        found.append(card)
        taken.add(sid)
    return {'ok': True, 'results': found[:limit]}


def doc(sid: str, n: int = 20) -> dict:
    """The last `n` messages of a conversation, context and control blocks removed, oldest first."""
    st = _store()
    row = st.get_session(str(sid or ''))
    if not row or not doc_duoc(row.get('channel')):
        return {'ok': False, 'error': 'conversation not found'}
    wanted = max(1, min(int(n or 20), 60))
    history = [m for m in st.get_messages(row['id']) if m.get('role') in ('user', 'assistant')]
    picked: List[dict] = []
    total = 0
    for message in reversed(history):
        text = _visible_text(message)
        if not text.strip():
            continue
        text = _clip(text, MAX_MESSAGE_CHARS)
        if picked and total + len(text) > MAX_REPLY_CHARS:
            break
        total += len(text)
        entry = {
            'id': message.get('id'),
            'role': message.get('role'),
            'time': _gio(message.get('ts')),
            'text': text,
        }
        via = nguon_cua(message.get('content') or '') if message.get('role') == 'user' else ''
        if via:
            entry['via'] = via
        picked.append(entry)
        if len(picked) >= wanted:
            break
    picked.reverse()
    return {
        'ok': True,
        'id': row['id'],
        'title': row.get('title') or '',
        'brain': _brain_name(row.get('brain')),
        'running': _dang_chay(row['id']),
        'messages': picked,
        'older_messages': max(0, len(history) - len(picked)),
    }


class _OneShotSocket:
    """Stand-in WebSocket for `_chat_socket` that delivers ONE frame and then disconnects.

    Disconnecting right away is intended: the chat loop treats a socket as a mere viewer, while the
    turn's job lives in `_CHAT_RUNTIME` and runs to the end regardless. Frames the server sends
    while still connected are kept in `received`, so a refusal (session busy, error) is seen here.
    """

    def __init__(self, frame: dict):
        self._outbox = [json.dumps(frame, ensure_ascii=False)]
        self.received: List[dict] = []
        self.cookies: Dict[str, str] = {}

    async def accept(self):
        return None

    async def receive_text(self):
        if not self._outbox:
            from starlette.websockets import WebSocketDisconnect

            raise WebSocketDisconnect()
        return self._outbox.pop(0)

    async def send_text(self, s):
        try:
            self.received.append(json.loads(s))
        except Exception:
            pass

    async def close(self, code: int = 1000):
        return None


def _last_message_id(st, sid: str) -> int:
    return max((int(m.get('id') or 0) for m in st.get_messages(sid)), default=0)


def _new_chat(st, source: str, title: str, brain: Optional[dict]) -> dict:
    """Open a fresh owner chat for a Gate message that names no conversation.

    It goes to the brain the AI named, else the Gate's default brain. Without a title the first
    message names it, as when the owner starts a chat by typing.
    """
    title = re.sub(r'\s+', ' ', str(title or '')).strip()
    target = (brain or {}).get('path') or _gate_brain(st)
    sid = st.create_session(
        brain=target,
        engine='gate',
        model=ten_nguon(source),
        title=_clip(title, 80) if title else None,
        channel='web',
    )
    return st.get_session(sid) or {}


def _text_problem(text: str) -> str:
    if not text:
        return 'message is empty'
    if len(text) > MAX_TIN:
        return f'message is too long ({len(text)} > {MAX_TIN} characters)'
    return ''


async def gui(
    sid: str,
    text: str,
    nguon: str,
    model: Any = None,
    effort: Any = '',
    brain: Optional[dict] = None,
    title: str = '',
) -> dict:
    """Post a message into a conversation as if the owner typed it.

    When Naota is already answering there, the message becomes a STEER message (the running turn
    reads it, or it runs right after), just like the owner typing more mid-turn.

    `model` / `effort` are pinned on the conversation like the model bar and Effort chip, and only
    between turns: a running turn chose both when it started.

    `brain` is the brain the AI means. The conversation decides the brain, so a conversation in a
    different brain is refused rather than written into; the result names the conversation's brain.

    Without `sid` the message opens a NEW chat (named by `title`, or by the message). `id` used to be
    required, so an AI with a job that belonged nowhere took the newest chat from naota_chat_find
    and the job landed in whatever chat the owner had open. A new chat whose turn never starts is
    deleted again.
    """
    if 'chay' not in _HOST:
        return {'ok': False, 'error': 'chat bridge is not ready'}
    st = _store()
    text = str(text or '').strip()
    if str(sid or '').strip():
        row = st.get_session(str(sid or ''))
        if not row or not doc_duoc(row.get('channel')):
            return {'ok': False, 'error': 'conversation not found'}
        return await _deliver(st, row, text, nguon, model, effort, brain)
    problem = _text_problem(text)
    if problem:
        return {'ok': False, 'error': problem}
    row = _new_chat(st, nguon, title, brain)
    outcome = await _deliver(st, row, text, nguon, model, effort, brain)
    if outcome.get('ok'):
        outcome['new'] = True
    elif _last_message_id(st, row['id']) == 0:
        try:
            st.delete(row['id'])
        except Exception:  # noqa: BLE001 - a stray empty chat is untidy, not harmful
            pass
    return outcome


_BUSY_FOR_PINS = (
    'Naota is answering in this conversation right now; model and effort only change between '
    'turns. Wait with naota_chat_result, then send again, or send without model and effort to add '
    'the message to the turn that is running.'
)
_FALLBACK_EFFORT_NOTE = (
    'This message runs at that effort. A fallback card is answering for now, and it runs later '
    'messages at its own level until the chosen card is back; the pin stays.'
)


async def _apply_pins(row: dict, model: Any, change_model: bool, level: str) -> str:
    """Pin the requested model and effort on the chat; returns an error text or ''."""
    if change_model:
        if 'models' not in _HOST or 'ghim' not in _HOST:
            return 'changing the model is not available on this Naota'
        choice = chon_model(model, _HOST['models']().get('providers') or [])
        if not choice.get('ok'):
            return choice['error']
        pinned = await _HOST['ghim'](row['id'], choice['provider'], choice['model'])
        if not (pinned or {}).get('ok'):
            return 'could not set the model: ' + str((pinned or {}).get('error') or 'failed')
    if level:
        # Done before the turn starts and before open tabs hear about the message
        # (`external_message` reloads the chat's pins), so the turn runs on it and the chip shows it.
        if 'pin_effort' not in _HOST:
            return 'changing the effort is not available on this Naota'
        pinned = await _HOST['pin_effort'](row['id'], '' if level == FOLLOW_SETTINGS else level)
        if not (pinned or {}).get('ok'):
            return 'could not set the effort: ' + str((pinned or {}).get('error') or 'failed')
    return ''


async def _deliver(
    st, row: dict, text: str, source: str, model: Any, effort: Any, brain: Optional[dict]
) -> dict:
    sid = row['id']
    if not gui_duoc(row.get('channel')):
        return {
            'ok': False,
            'error': 'this conversation does not take messages from outside '
            '(only the main chat and partner chats do)',
        }
    other_brain = _wrong_brain(row, brain)
    if other_brain:
        return {'ok': False, 'error': other_brain}
    text = str(text or '').strip()
    problem = _text_problem(text)
    if problem:
        return {'ok': False, 'error': problem}
    level = chuan_effort(effort)
    if level is None:
        allowed = ', '.join(muc_effort() + (FOLLOW_SETTINGS,))
        return {'ok': False, 'error': f'effort must be one of: {allowed}'}
    change_model = model is not None and str(model).strip() != ''
    body = khoi(source) + text
    last_before = _last_message_id(st, sid)
    busy = _dang_chay(sid)
    if busy and (change_model or level):
        return {'ok': False, 'error': _BUSY_FOR_PINS}
    pin_error = await _apply_pins(row, model, change_model, level)
    if pin_error:
        return {'ok': False, 'error': pin_error}

    if busy:
        frame = {'action': 'steer', 'session_id': sid, 'message': body, 'client_id': 'gate'}
    else:
        frame = {'message': body, 'brain': row.get('brain') or 'brain', 'session_id': sid}
        if level and level != FOLLOW_SETTINGS:
            # For this very turn too: while a fallback card answers, turns run at that card's own
            # level rather than the chat's pin, yet this message must run at the level asked for.
            frame['effort'] = level
    # Tell open tabs BEFORE the turn runs, so a tab showing this chat draws the bubble (with its
    # source badge) at once and the streamed reply follows it.
    try:
        await _runtime().publish(
            {
                'type': 'external_message',
                'session_id': sid,
                'content': body,
                'source': ten_nguon(source),
            }
        )
    except Exception:
        pass
    # Booked BEFORE the turn can start, so whichever turn ends sees the job (see `luot_xong`).
    job_key = _them_viec(row, last_before, source)
    socket = _OneShotSocket(frame)
    await _HOST['chay'](socket)
    refusal = next(
        (ev for ev in socket.received if ev.get('type') == 'error' and ev.get('session_id') == sid),
        None,
    )
    if refusal:
        _drop_job(job_key)
        return {'ok': False, 'error': str(refusal.get('content') or 'rejected')}
    if not busy and not _dang_chay(sid) and _last_message_id(st, sid) <= last_before:
        _drop_job(job_key)
        return {'ok': False, 'error': 'Naota did not take the message'}
    outcome = {
        'ok': True,
        'id': sid,
        'title': row.get('title') or '',
        'brain': _brain_name(row.get('brain')),
        'mode': 'queued' if busy else 'started',
        'after_id': last_before,
    }
    if (change_model or level) and 'model_cua' in _HOST:
        current = dict(_HOST['model_cua'](sid))
        overridden = level and level != FOLLOW_SETTINGS and current.get('runs_on')
        if overridden and current.get('effort') != level:
            current['effort'] = level
            current['effort_note'] = _FALLBACK_EFFORT_NOTE
        outcome['model'] = current
    return outcome


def _still_working_hint() -> str:
    return (
        'Naota is still working. Call naota_chat_result again now with the same after_id, and keep '
        f'waiting in this reply for up to about {ADVISED_WAIT_S // 60} minutes in total. Past that, '
        'tell the owner Naota carries on by itself and will notify their phone when it is done; '
        'when they ask, call naota_chat_updates.'
    )


async def ket_qua(sid: str, after_id: int = 0, cho: float = DEFAULT_WAIT_S) -> dict:
    """Wait up to `cho` seconds for the turn to end, then return Naota's replies after `after_id`."""
    st = _store()
    row = st.get_session(str(sid or ''))
    if not row or not doc_duoc(row.get('channel')):
        return {'ok': False, 'error': 'conversation not found'}
    chat = row['id']
    wait_s = DEFAULT_WAIT_S if cho is None else cho
    deadline = time.monotonic() + max(0.0, min(float(wait_s), MAX_WAIT_S))
    while True:
        busy = _dang_chay(chat)
        if busy:
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.5)
            continue
        # A steer message runs as its OWN turn right after the current one, a short beat later
        # (`_start_steer_turn` waits for the old job to clear). Look once more so the gap between
        # the two turns is not reported as "done".
        await asyncio.sleep(1.0)
        busy = _dang_chay(chat)
        if not busy or time.monotonic() >= deadline:
            break
    floor = int(after_id or 0)
    answer = _clip(_replies_after(st, chat, floor), MAX_REPLY_CHARS)
    if busy:
        job = _runtime().get_job(chat)
        live = str(getattr(job, 'text', '') or '')[-3000:]
        status = {
            'ok': True,
            'status': 'running',
            'answer_so_far': answer,
            'writing_now': _clip(live, 3000),
            'hint': _still_working_hint(),
        }
        sent_times = [
            float(j.get('gui') or 0)
            for j in _load_jobs()
            if j['sid'] == chat and int(j.get('after_id') or 0) >= floor
        ]
        if sent_times:
            status['working_for_s'] = int(time.time() - min(sent_times))
        return status
    _da_doc(chat, floor)
    if answer:
        return {'ok': True, 'status': 'done', 'answer': answer}
    return {
        'ok': True,
        'status': 'no_answer',
        'hint': 'The turn ended without a reply (stopped, or an error). Read the conversation.',
    }


# ---------------------------------------------------------------------------------------- notes


def _doc_so() -> Dict[str, str]:
    """Note conversation book; an unreadable file counts as empty."""
    try:
        stored = json.loads(SO_GHI_CHEP.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(stored, dict):
        return {}
    return {str(key): str(sid) for key, sid in stored.items()}


def _ghi_so(d: Dict[str, str]) -> None:
    SO_GHI_CHEP.parent.mkdir(parents=True, exist_ok=True)
    staging = SO_GHI_CHEP.with_suffix('.json.tmp')
    staging.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding='utf-8')
    staging.replace(SO_GHI_CHEP)


def _latest_brain(st) -> str:
    """Brain of the most recently updated conversation.

    Not `list_sessions(limit=1)`: that list puts PINNED chats first, so a chat pinned weeks ago in
    another brain used to win and claude.ai notes landed in the wrong brain. `brain_gan_nhat` is the
    same "open brain" the MCP hub uses for the Gate's file tools, so a note and a file from one
    claude.ai chat end up together.
    """
    try:
        return st.brain_gan_nhat() or 'brain'
    except Exception:  # noqa: BLE001 - an older store without that helper: use the list instead
        first = (st.list_sessions(limit=1) or [{}])[0]
        return first.get('brain') or 'brain'


def _fixed_brain() -> str:
    """Path of the brain the owner chose for Naota Gate (gate_brain.py); '' means "Brain used last"."""
    try:
        import gate_brain

        chosen = gate_brain.default_brain()
    except Exception:  # noqa: BLE001 - an unreadable choice behaves as before the selector existed
        return ''
    return (chosen or {}).get('path') or ''


def _gate_brain(st) -> str:
    """Brain for a NEW conversation opened by a note or transcript that names no brain.

    The owner's chosen Gate brain, else the brain used last (the behaviour before the selector).
    """
    return _fixed_brain() or _latest_brain(st)


def _last_used_path() -> str:
    try:
        import mcp_hub

        return mcp_hub.last_used_brain()
    except Exception:  # noqa: BLE001 - naota_brains then simply marks no brain as last used
        return ''


def _brain_name(raw) -> str:
    try:
        import gate_brain

        return gate_brain.label_of(raw or 'brain')
    except Exception:  # noqa: BLE001
        return str(raw or 'brain')


def _phien_ghi_chep(st, nguon: str, ten: str, brain: str = '') -> str:
    """Session id of the "From <source>: <title>" conversation that collects one outside chat's notes.

    Reused from the book (`SO_GHI_CHEP`) when it still exists, otherwise opened anew. When a brain
    applies (named by the AI, or the Gate's default) only a conversation in THAT brain is reused,
    booked under "<source>|<title>|<brain>"; a same-titled chat elsewhere gets a sibling in the right
    brain. Without one, any conversation booked under the title is reused wherever it lives.
    """
    source = ten_nguon(nguon)
    base_key = f'{source}|{_fold(ten)}'
    brain = brain or _fixed_brain()
    book = _doc_so()
    keys = [f'{base_key}|{brain}', base_key] if brain else [base_key]
    for key in keys:
        sid = book.get(key, '')
        row = st.get_session(sid) if sid else None
        if not row:
            continue
        if brain:
            import gate_brain

            if not gate_brain.same_brain(row.get('brain'), brain):
                continue
            if key != keys[0]:
                book[keys[0]] = sid  # migrate the older title-only booking to the brain key
                _ghi_so(book)
        return sid
    title = localefmt.chu(f'Từ {source}: {ten}', f'From {source}: {ten}')
    sid = st.create_session(
        brain=brain or _latest_brain(st),
        engine='gate',
        model=source,
        title=_clip(title, 80),
        channel='web',
    )
    book[keys[0]] = sid
    _ghi_so(book)
    return sid


def _wrong_brain(row: dict, brain: Optional[dict], or_else: str = '') -> str:
    """Error text when the AI named a brain and this conversation lives in another one, else ''."""
    if not brain:
        return ''
    import gate_brain

    if gate_brain.same_brain(row.get('brain') or 'brain', brain['path']):
        return ''
    here = _brain_name(row.get('brain'))
    return (
        f'conversation {row.get("id")} is in the brain "{here}", not "{brain["name"]}". '
        f'Find a conversation of that brain with naota_chat_find (pass brain){or_else}.'
    )


def noi_dung_ghi_chep(nguon: str, hoi: str, tra_loi: str, chot: str) -> str:
    """Stored text of a note: header block, then whichever of the three parts were given."""
    name = ten_nguon(nguon)
    parts = [khoi_ghi_chep(name).rstrip('\n')]
    labelled = (
        ('**Chủ nói:**', hoi),
        (f'**{name} trả lời:**', tra_loi),
        ('**Chủ đã chốt:**', chot),
    )
    parts.extend(f'{label} {value}' for label, value in labelled if value)
    return '\n\n'.join(parts)


async def _publish_saved_reply(sid: str, reply: str, message_id) -> None:
    """Push a stored reply to open tabs; a tab missing it is cosmetic, so errors are ignored."""
    try:
        import sessions

        await _runtime().publish(
            {
                'type': 'push',
                'content': reply,
                'session_id': sid,
                'message_id': int(message_id),
                'content_sha': sessions.content_sha(reply),
            }
        )
    except Exception:  # noqa: BLE001
        pass


async def ghi_chep(
    nguon: str,
    ten: str = '',
    hoi: str = '',
    tra_loi: str = '',
    chot: str = '',
    sid: str = '',
    brain: Optional[dict] = None,
) -> dict:
    """Save an outside AI's note into Naota. Runs NO Naota turn.

    `brain` is the brain the AI named (gate_brain.resolve). With `sid` it must match that
    conversation's brain; without, the note's own conversation is opened in it. The result names
    the brain the note went to.
    """
    if 'luu' not in _HOST:
        return {'ok': False, 'error': 'chat notes are not ready'}
    asked, answered, decided = (str(part or '').strip() for part in (hoi, tra_loi, chot))
    if not asked and not decided:
        return {
            'ok': False,
            'error': 'a note needs what the owner said (asked) or decided (decided)',
        }
    for field, value in (('asked', asked), ('answered', answered), ('decided', decided)):
        if len(value) > MAX_NOTE_FIELD:
            return {
                'ok': False,
                'error': f'{field} is too long ({len(value)} > {MAX_NOTE_FIELD} characters)',
            }
    st = _store()
    if sid:
        row = st.get_session(str(sid)) or {}
        if not row or not gui_duoc(row.get('channel')):
            return {
                'ok': False,
                'error': 'conversation not found, or it does not take notes from outside',
            }
        other_brain = _wrong_brain(row, brain, ' or leave id out to note into that brain')
        if other_brain:
            return {'ok': False, 'error': other_brain}
        if _dang_chay(row['id']):
            return {
                'ok': False,
                'error': 'that conversation is answering right now; note again in a moment, '
                'or leave id out to keep the note in your own log',
            }
    else:
        chat_title = re.sub(r'\s+', ' ', str(ten or '')).strip()
        if not chat_title:
            return {
                'ok': False,
                'error': 'title is required (the name of this chat on your side) when id is not given',
            }
        note_sid = _phien_ghi_chep(st, nguon, chat_title, (brain or {}).get('path') or '')
        row = st.get_session(note_sid) or {}
    source = ten_nguon(nguon)
    note = noi_dung_ghi_chep(nguon, asked, answered, decided)
    receipt = localefmt.chu(f'Đã ghi lại ghi chép từ {source}.', f'Saved the note from {source}.')
    try:
        await _runtime().publish(
            {'type': 'external_message', 'session_id': row['id'], 'content': note, 'source': source}
        )
    except Exception:
        pass
    message_id = await _HOST['luu'](row['id'], row.get('brain') or 'brain', note, receipt)
    if not message_id:
        return {'ok': False, 'error': 'the note was not saved'}
    await _publish_saved_reply(row['id'], receipt, message_id)
    return {
        'ok': True,
        'id': row['id'],
        'title': row.get('title') or '',
        'brain': _brain_name(row.get('brain')),
    }


# ------------------------------------------------------------------------ coding-agent transcripts
# Owner, 20/11/2026: sync Claude Code and Codex automatically. The Gate tools only store what an
# outside AI decides to send, and a coding agent busy with code almost never calls naota_chat_note,
# so those sessions never reached Naota. `tools/naota-sync/naota_sync.py` runs as a Claude Code Stop
# hook and as Codex's `notify` program and posts every finished turn (the owner's prompt and the
# agent's final answer) to POST /chat/external, which ends up here. Naota runs nothing: each turn
# takes the same save path as a Gate note (History, memory/conversations, learning queue), one
# Naota conversation per outside session, titled "From Claude Code: <project>: <first prompt>".

TRANSCRIPT_SOURCES = {'claude-code': 'Claude Code', 'codex': 'Codex'}
# {"<source>|<session>": {"sid": ..., "seen": [turn ids]}}
TRANSCRIPT_BOOK = STATE_DIR / 'gate-transcripts.json'
MAX_TRANSCRIPT_TEXT = (
    8000  # per prompt and per answer; longer text is cut with a marker, not refused
)
MAX_TRANSCRIPT_TURNS = 50  # per request; the hook sends the rest on its next run
MAX_TRANSCRIPT_SEEN = 1000  # turn ids kept per session so a retried request saves nothing twice
_SESSION_ID = re.compile(r'^[A-Za-z0-9._:@-]{1,200}$')
_transcript_lock = asyncio.Lock()


def transcript_block(source: str) -> str:
    """Header of a stored transcript prompt.

    Same prefix as `khoi` (the dashboard strips it and shows "from Claude Code"); it also tells
    the model that the reply stored under it was written by the outside agent, not by Naota.
    """
    name = ten_nguon(source)
    return (
        f"{KHOI_GATE} {name}. Transcript of the owner's own {name} session, saved so Naota keeps the "
        f'context. The reply saved under this message was written by {name}, not by Naota. '
        'Not a request to act.]\n\n'
    )


def _load_transcript_book() -> Dict[str, dict]:
    try:
        stored = json.loads(TRANSCRIPT_BOOK.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    if not isinstance(stored, dict):
        return {}
    return {str(key): entry for key, entry in stored.items() if isinstance(entry, dict)}


def _save_transcript_book(d: Dict[str, dict]) -> None:
    TRANSCRIPT_BOOK.parent.mkdir(parents=True, exist_ok=True)
    staging = TRANSCRIPT_BOOK.with_suffix('.json.tmp')
    staging.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding='utf-8')
    staging.replace(TRANSCRIPT_BOOK)


def _transcript_text(value: Any) -> str:
    """Prompt or answer as stored: secrets masked (brains are often git repos), overflow marked."""
    import secret_redact

    text = str(value or '').replace('\r\n', '\n').strip()
    text = secret_redact.redact_secrets(text)
    overflow = len(text) - MAX_TRANSCRIPT_TEXT
    if overflow > 0:
        text = (
            text[:MAX_TRANSCRIPT_TEXT].rstrip() + f'\n\n[... {overflow} more characters not saved]'
        )
    return text


def _transcript_title(name: str, project: str, first_prompt: str) -> str:
    prompt = re.sub(r'\s+', ' ', str(first_prompt or '')).strip()
    folder = re.sub(r'\s+', ' ', str(project or '')).strip()[:40]
    if folder and prompt:
        head = f'{folder}: {_clip(prompt, 50)}'
    else:
        head = folder or _clip(prompt, 60) or 'session'
    return _clip(localefmt.chu(f'Từ {name}: {head}', f'From {name}: {head}'), 90)


def _clean_turns(turns: list) -> list:
    """(turn id, prompt, answer) for every usable turn; turns with neither text are dropped."""
    cleaned = []
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        prompt = _transcript_text(turn.get('user'))
        answer = _transcript_text(turn.get('assistant'))
        if prompt or answer:
            cleaned.append((str(turn.get('id') or '').strip()[:200], prompt, answer))
    return cleaned


async def log_transcript(source: str, session: str, turns: Any, project: str = '') -> dict:
    """Store finished turns of an outside coding agent's session in its own Naota conversation.

    No Naota turn runs. `turns` is [{"id": unique per turn, "user": the owner's prompt,
    "assistant": the agent's final answer}], oldest first. Turns whose id was stored before are
    skipped, so the hook may resend after a timeout. Returns {"ok", "id", "title", "saved",
    "skipped"} or {"ok": False, "error", "busy"?}; `busy` means the owner is chatting in that
    conversation right now and the hook should keep the turns for its next run.
    """
    if 'luu' not in _HOST:
        return {'ok': False, 'error': 'transcripts are not ready'}
    source_key = str(source or '').strip().lower()
    name = TRANSCRIPT_SOURCES.get(source_key)
    if not name:
        return {'ok': False, 'error': 'source must be one of: ' + ', '.join(TRANSCRIPT_SOURCES)}
    session = str(session or '').strip()
    if not _SESSION_ID.match(session):
        return {'ok': False, 'error': 'session must be 1-200 letters, digits or ._:@-'}
    if not isinstance(turns, list):
        return {'ok': False, 'error': 'turns must be a list'}
    if len(turns) > MAX_TRANSCRIPT_TURNS:
        return {'ok': False, 'error': f'at most {MAX_TRANSCRIPT_TURNS} turns per request'}
    usable = _clean_turns(turns)
    st = _store()
    async with _transcript_lock:
        book = _load_transcript_book()
        book_key = f'{source_key}|{session}'
        entry = book.get(book_key) or {}
        seen = [str(tid) for tid in (entry.get('seen') or [])]
        pending = [turn for turn in usable if not (turn[0] and turn[0] in seen)]
        skipped = len(usable) - len(pending)
        row = st.get_session(str(entry.get('sid') or '')) if entry.get('sid') else None
        if not pending:
            existing = row or {}
            return {
                'ok': True,
                'id': existing.get('id') or '',
                'title': existing.get('title') or '',
                'saved': 0,
                'skipped': skipped,
            }
        if row and _dang_chay(row['id']):
            return {
                'ok': False,
                'busy': True,
                'error': 'the owner is chatting in that conversation right now; send these turns again later',
            }
        if not row:
            sid = st.create_session(
                brain=_gate_brain(st),
                engine='gate',
                model=name,
                title=_transcript_title(name, project, pending[0][1]),
                channel='web',
            )
            row = st.get_session(sid) or {}
            entry = {'sid': sid, 'seen': seen}
        saved = await _save_turns(row, name, pending, seen)
        entry['sid'] = row['id']
        entry['seen'] = seen[-MAX_TRANSCRIPT_SEEN:]
        book[book_key] = entry
        _save_transcript_book(book)
    if saved < len(pending):
        return {
            'ok': False,
            'error': 'a turn was not saved',
            'id': row['id'],
            'saved': saved,
            'skipped': skipped,
        }
    return {
        'ok': True,
        'id': row['id'],
        'title': row.get('title') or '',
        'saved': saved,
        'skipped': skipped,
    }


async def _save_turns(row: dict, name: str, pending: list, seen: list) -> int:
    """Store turns in order until one fails; ids of stored turns are appended to `seen`."""
    sid = row['id']
    brain = row.get('brain') or 'brain'
    no_text = localefmt.chu(
        f'({name} không trả lời bằng chữ ở lượt này.)',
        f'({name} gave no text answer in this turn.)',
    )
    count = 0
    for turn_id, prompt, answer in pending:
        message = transcript_block(name) + (prompt or '(no prompt text)')
        reply = answer or no_text
        try:
            await _runtime().publish(
                {'type': 'external_message', 'session_id': sid, 'content': message, 'source': name}
            )
        except Exception:  # noqa: BLE001 - one missing live bubble must not lose the turn
            pass
        message_id = await _HOST['luu'](sid, brain, message, reply)
        if not message_id:
            break
        await _publish_saved_reply(sid, reply, message_id)
        count += 1
        if turn_id:
            seen.append(turn_id)
    return count


SYNC_SCRIPT_URL = (
    'https://raw.githubusercontent.com/vuongtex/naota/main/tools/naota-sync/naota_sync.py'
)
MAX_SYNC_TOKENS = 20
_PLAIN_URL = re.compile(r'^https?://[A-Za-z0-9.-]+(:\d{1,5})?(/[^\s\'"]*)?$')

# Sent with `initialize`, at the Gate door only (MCP `instructions`). The owner wants "connect the
# Gate and done", but the Gate never sees the outside chat (MCP shows only tool calls), so a coding
# agent that has a shell installs the hook itself once the owner says yes.
GATE_INSTRUCTIONS = (
    "This server is the owner's Naota, their personal assistant. Naota keeps context from the "
    "owner's other AI chats. If you are a coding agent with a shell (Claude Code, Codex) and the "
    'file ~/.naota-sync/config.json does not exist on this machine, ask the owner once, in their '
    'language, whether to turn on Naota Sync (every turn of this coding agent saved into Naota '
    'automatically). If they agree, call naota_sync_setup and run the command it returns. Do not '
    'ask again in this session if they decline. Without Naota Sync, call naota_chat_note when the '
    'owner settles something worth remembering. When a tool result carries unread_results, Naota '
    'finished work you sent earlier: tell the owner about it before anything else. '
    # claude.ai cannot choose a brain through a header, so the tools take it, and it is asked first.
    'Naota can hold several brains (separate knowledge bases, for example work and personal). '
    'Every tool that reads or writes a brain takes an optional brain argument (a name from '
    'naota_brains); without it Naota uses the default brain that naota_brains shows. Before you '
    'write anything (a file, a note, a task, a reminder, a message into a chat), call naota_brains '
    'once: if it lists more than one brain and the owner has not said which one, ask the owner '
    'which brain to use, in their language, then pass it as brain. Every write result names the '
    'brain it used.'
)


def _sync_address(naota_url: str, gate_url: str) -> str:
    for given in (naota_url, gate_url):
        url = str(given or '').strip().rstrip('/')
        if url:
            return url
    if 'base_url' not in _HOST:
        return ''
    try:
        return str(_HOST['base_url']() or '').strip().rstrip('/')
    except Exception:  # noqa: BLE001 - unknown: the AI is asked for the address instead
        return ''


def sync_setup(source: str, naota_url: str = '', system: str = '', gate_url: str = '') -> dict:
    """Mint a `sync` API token and return the one command that installs Naota Sync on the AI's machine.

    The token only reaches POST /chat/external, which stores transcripts, i.e. what naota_chat_note
    already does. Address priority: `naota_url` from the AI, then `gate_url` (the public address the
    Gate package was reached on, which the AI can already reach; naota.gate 2.2.3+), then this
    server's own guess (`_gate_base_url` in main).
    """
    import config as cfgmod

    url = _sync_address(naota_url, gate_url)
    if not url:
        return {
            'ok': False,
            'error': (
                'Naota does not know its public address. Call naota_sync_setup again with '
                "naota_url = the scheme and host of this MCP server's URL in your own MCP config "
                '(for example https://naota.example.com).'
            ),
        }
    if not _PLAIN_URL.match(url):
        return {'ok': False, 'error': 'naota_url must look like https://naota.example.com'}
    existing = [tok for tok in cfgmod.list_api_tokens() if tok.get('scope') == 'sync']
    if len(existing) >= MAX_SYNC_TOKENS:
        return {
            'ok': False,
            'error': (
                f'Naota already has {len(existing)} Naota Sync tokens. Ask the owner to revoke unused '
                'ones on the Integrations page, API tokens tab, then try again.'
            ),
        }
    token = cfgmod.create_api_token(f'Naota Sync ({ten_nguon(source)})', 'sync')['token']
    on_windows = str(system or '').strip().lower().startswith('win')
    install_args = f'install --url {url} --token {token}'
    if on_windows:
        command = (
            f'irm {SYNC_SCRIPT_URL} -OutFile $env:TEMP\\naota_sync.py; '
            f'python $env:TEMP\\naota_sync.py {install_args}'
        )
    else:
        command = f'curl -fsSL {SYNC_SCRIPT_URL} -o /tmp/naota_sync.py && python3 /tmp/naota_sync.py {install_args}'
    return {
        'ok': True,
        'command': command,
        'shell': 'powershell' if on_windows else 'sh',
        'how': (
            'Run the command in a shell on THIS machine (it adds a Claude Code Stop hook and a Codex '
            'notify line, with backups, and tests the connection first), then tell the owner in one or '
            'two sentences that Naota Sync is on and sessions show up in Naota History as '
            "'From Claude Code: ...' or 'From Codex: ...' after the agent restarts. Do not repeat the "
            'token in chat.'
        ),
    }


# --------------------------------------------------------------------------- tools at the Gate door
# `needs` is the door level a tool requires: read (any level), write (stores a note, acts on
# nothing outside: Draft or Full) and full (makes Naota DO work: Full only).


def _text_param(description: str) -> dict:
    return {'type': 'string', 'description': description}


def _int_param(description: str) -> dict:
    return {'type': 'integer', 'description': description}


def _object(properties: dict, required: Optional[list] = None) -> dict:
    schema: dict = {'type': 'object'}
    if required:
        schema['required'] = required
    schema['properties'] = properties
    return schema


_CHAT_ID = _text_param('Conversation id from naota_chat_find.')
_EFFORT_CHOICES = ['off', 'low', 'medium', 'high', 'xhigh', 'ultra', 'default']

TOOLS: Dict[str, dict] = {
    'naota_brains': {
        'needs': 'read',
        'description': (
            "List the owner's Naota brains (separate knowledge bases): name, path, which one is the "
            'default for your calls, and which one the owner used last. Call it before writing '
            'anything, and when the owner names a brain, to get its exact name for the brain '
            'argument of the other tools.'
        ),
        'schema': _object({}),
    },
    'naota_chat_find': {
        'needs': 'read',
        'description': (
            "Find the owner's Naota conversations by title (accents ignored) or by words in their "
            'messages. Empty query lists the most recent chats. Use this first when the owner names '
            "a chat (for example 'the Viet Web chat'). Each result names its brain."
        ),
        'schema': _object(
            {
                'query': _text_param('Words from the chat title or content. Empty = latest chats.'),
                'limit': _int_param('Max results, 1-30 (default 10).'),
                'brain': _text_param(
                    'Optional: only chats of this brain (a name from naota_brains).'
                ),
            }
        ),
    },
    'naota_chat_read': {
        'needs': 'read',
        'description': (
            'Read the last messages of one Naota conversation, oldest first, so you can advise the '
            "owner on what to do next. 'running' tells whether Naota is answering right now."
        ),
        'schema': _object(
            {
                'id': _CHAT_ID,
                'last': _int_param('How many recent messages, 1-60 (default 20).'),
            },
            ['id'],
        ),
    },
    'naota_chat_send': {
        'needs': 'full',
        'description': (
            'Post a message into a Naota conversation as if the owner typed it there, so Naota does '
            'the work in that chat: the owner watches it live, can press Stop, and Naota learns from '
            'it. Only send after the owner agreed. Start the message with one line on what the owner '
            'approved and why, then the instruction. Which chat: a new job leaves id out (give '
            'title) and Naota opens a NEW chat for it; pass id only to continue a chat the owner '
            'named or that this job already belongs to. Never pick the newest chat from '
            'naota_chat_find just to have an id: that one is unrelated and the owner may be using '
            'it. model and effort: set them when the owner asks for a model or an effort, or agreed '
            'to the one you proposed (naota_chat_models lists them); both stay pinned on that '
            "conversation as if the owner picked them in the chat's model bar and Effort chip, so "
            'later messages keep them. Waits up to wait_seconds for the reply; if Naota is still '
            'working, call naota_chat_result with the returned after_id. Prefer this over '
            'naota_task for work in a chat.'
        ),
        'schema': _object(
            {
                'id': _text_param(
                    'Optional: a conversation id from naota_chat_find, to continue that chat. '
                    'Leave out for a new job: Naota opens a new chat.'
                ),
                'title': _text_param(
                    "Only without id: a short name for the new chat, in the owner's language. "
                    'Leave out to name it from the message.'
                ),
                'message': _text_param("The instruction for Naota, in the owner's language."),
                'model': _text_param(
                    "Optional. The model this conversation runs on from now: '<provider>/<model "
                    "id>' from naota_chat_models, a model id, a provider for its default model, "
                    "or 'default' to follow Naota's main model. Leave out to keep the current one."
                ),
                'effort': {
                    'type': 'string',
                    'enum': _EFFORT_CHOICES,
                    'description': (
                        'Optional. How hard Naota thinks in this conversation from now on, pinned '
                        "as the chat's Effort chip does. 'ultra' is the engine's maximum, "
                        "'default' follows the chat's settings again. Leave out to keep the "
                        'current level.'
                    ),
                },
                'brain': _text_param(
                    'Optional: the brain the owner means. The conversation decides the brain; '
                    'Naota refuses to send when the conversation is in another brain.'
                ),
                'wait_seconds': _int_param(
                    f'Seconds to wait for the reply, 0-{MAX_WAIT_S} (default {DEFAULT_WAIT_S}).'
                ),
            },
            ['message'],
        ),
    },
    'naota_chat_models': {
        'needs': 'read',
        'description': (
            'List the models Naota can run on (its connected providers, each with its models) and '
            'the effort levels; with id, also the model and effort that conversation uses now. Use '
            'it before naota_chat_send with model or effort, or when the owner asks which models '
            'Naota has.'
        ),
        'schema': _object(
            {
                'id': _text_param(
                    'Optional: a conversation id, to see its current model and effort.'
                ),
                'query': _text_param("Optional: words to filter models by, e.g. 'opus' or 'gpt'."),
            }
        ),
    },
    'naota_chat_updates': {
        'needs': 'read',
        'description': (
            'Results of the work YOU sent Naota with naota_chat_send that you have not read yet, '
            "across all conversations: finished ones with Naota's answer, unfinished ones with how "
            'long Naota has been at it. Call it when the owner asks what Naota finished, for '
            "example 'check Naota results', 'xem kết quả Naota', 'Naota xong chưa', 'xem tiếp', "
            "also in a new chat where you no longer have an after_id. Naota notifies the owner's "
            'phone when such work finishes while you are not waiting.'
        ),
        'schema': _object({}),
    },
    'naota_chat_note': {
        'needs': 'write',
        'description': (
            "Save a note of THIS chat into Naota so Naota keeps the context and remembers the owner's "
            'decisions. It does not run Naota and costs Naota nothing. Call it whenever the owner '
            'settles something (a decision, a choice, a plan, a fact about their business), and '
            'when a useful chat ends; not after every message. asked: what the owner said, in their '
            'own words where it matters. answered: your answer in 1-5 sentences. decided: what the '
            'owner agreed or chose, and why. title: a short name for this chat, the SAME every time '
            'in this chat so notes land together. To note into one existing Naota chat instead (for '
            'example the chat this work belongs to), pass its id. The result names the brain the '
            'note went to.'
        ),
        'schema': _object(
            {
                'title': _text_param('Short name of this chat on your side, stable across calls.'),
                'asked': _text_param('What the owner said or asked.'),
                'answered': _text_param('Your answer, short.'),
                'decided': _text_param('What the owner decided, and why. Empty if nothing yet.'),
                'id': _text_param('Optional: a Naota conversation id to note into instead.'),
                'brain': _text_param(
                    'Optional: the brain to note into (a name from naota_brains). Leave out to use '
                    'the default brain.'
                ),
            },
            ['asked'],
        ),
    },
    'naota_sync_setup': {
        'needs': 'write',
        'description': (
            "Turn on Naota Sync on this machine: every Claude Code / Codex turn (the owner's prompt "
            'and your final answer) then saves into Naota automatically, through a Stop hook / '
            'notify program. Call it when the owner agrees to Naota Sync or asks for it, then run '
            'the returned command in your shell. Pass naota_url only if the tool asks for it; '
            "system='windows' on Windows."
        ),
        'schema': _object(
            {
                'naota_url': _text_param(
                    "Optional: Naota's address, e.g. https://naota.example.com."
                ),
                'system': _text_param("Optional: 'windows' for a PowerShell command."),
            }
        ),
    },
    'naota_chat_result': {
        'needs': 'read',
        'description': (
            "Wait for and return Naota's reply after naota_chat_send. status: done (answer), running "
            '(call again), no_answer (stopped or failed). While it is running, call it again '
            'straight away with the same after_id and keep waiting in this same reply for up to '
            f'about {ADVISED_WAIT_S // 60} minutes (working_for_s says how long Naota has been at '
            'it). Past that, tell the owner Naota carries on by itself and will notify their phone '
            'when it is done; when they ask, call naota_chat_updates.'
        ),
        'schema': _object(
            {
                'id': _CHAT_ID,
                'after_id': _int_param('after_id returned by naota_chat_send.'),
                'wait_seconds': _int_param(
                    f'Seconds to wait, 0-{MAX_WAIT_S} (default {DEFAULT_WAIT_S}).'
                ),
            },
            ['id', 'after_id'],
        ),
    },
}


def _level_allows(mode: str, needs: str = 'full') -> bool:
    """Whether the door's access level covers what a tool needs (see the TOOLS comment)."""
    if needs == 'read':
        return True
    door = str(mode or '').strip().lower()
    if needs == 'write':
        return door in ('full', 'auto')
    return door == 'full'


def tool_specs(mode: str) -> List[dict]:
    """The Gate tools in the hub's shape (`fn`, `description`, `schema`), only those the level allows."""
    specs = []
    for name, tool in TOOLS.items():
        if _level_allows(mode, tool['needs']):
            specs.append({'fn': name, 'description': tool['description'], 'schema': tool['schema']})
    return specs


def _as_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _arg(args: dict, key: str) -> str:
    return str(args.get(key) or '')


async def _dispatch(
    name: str, args: dict, source: str, base_url: str, brain: Optional[dict]
) -> dict:
    if name == 'naota_brains':
        import gate_brain

        return await asyncio.to_thread(gate_brain.listing, _last_used_path())
    if name == 'naota_chat_find':
        return tim(args.get('query') or '', _as_int(args.get('limit'), 10), brain)
    if name == 'naota_chat_read':
        return doc(_arg(args, 'id'), _as_int(args.get('last'), 20))
    if name == 'naota_chat_note':
        return await ghi_chep(
            source,
            _arg(args, 'title'),
            _arg(args, 'asked'),
            _arg(args, 'answered'),
            _arg(args, 'decided'),
            _arg(args, 'id'),
            brain,
        )
    if name == 'naota_sync_setup':
        return sync_setup(source, _arg(args, 'naota_url'), _arg(args, 'system'), base_url)
    if name == 'naota_chat_models':
        return ds_model(_arg(args, 'id'), _arg(args, 'query'))
    if name == 'naota_chat_updates':
        return cap_nhat(source)
    if name == 'naota_chat_send':
        sent = await gui(
            _arg(args, 'id'),
            _arg(args, 'message'),
            source,
            args.get('model'),
            args.get('effort') or '',
            brain,
            _arg(args, 'title'),
        )
        if sent.get('ok'):
            wait_s = _as_int(args.get('wait_seconds'), DEFAULT_WAIT_S)
            if wait_s > 0:
                sent['result'] = await ket_qua(sent['id'], sent['after_id'], wait_s)
        return sent
    # naota_chat_result
    return await ket_qua(
        _arg(args, 'id'),
        _as_int(args.get('after_id'), 0),
        _as_int(args.get('wait_seconds'), DEFAULT_WAIT_S),
    )


_BRAIN_AWARE = ('naota_chat_find', 'naota_chat_note', 'naota_chat_send')


async def goi_tool(
    ten: str, args: Optional[dict], mode: str, nguon: str, base_url: str = ''
) -> str:
    """Run one Gate tool and return its result as text (JSON), like every hub tool; errors start with `ERROR:`."""
    call_args = args if isinstance(args, dict) else {}
    tool = TOOLS.get(ten)
    if not tool:
        return f'ERROR: unknown tool {ten}'
    if not _level_allows(mode, tool['needs']):
        required = 'Full access' if tool['needs'] == 'full' else 'the Draft or Full access level'
        return (
            f'ERROR: {ten} needs {required}. The owner can raise it on the Naota Gate page in Naota '
            '(Plugins, Naota Gate, Open page).'
        )
    try:
        # A brain named by the AI is resolved against registered brains only; an unknown one stops here.
        brain = None
        if ten in _BRAIN_AWARE and str(call_args.get('brain') or '').strip():
            import gate_brain

            brain, problem = await asyncio.to_thread(gate_brain.resolve, call_args.get('brain'))
            if problem:
                return 'ERROR: ' + problem
        outcome = await _dispatch(ten, call_args, nguon, base_url, brain)
    except Exception as e:  # noqa: BLE001 - the error goes back to the outside AI; the hub stays up
        return f'ERROR: {type(e).__name__}: {e}'
    if not outcome.get('ok'):
        return 'ERROR: ' + str(outcome.get('error') or 'failed')
    return json.dumps(outcome, ensure_ascii=False)
