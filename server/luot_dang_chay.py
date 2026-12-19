"""Registry of chat turns running right now, per brain, so delegation tools know who asked.

Background work handed off from chat (tool `naota_task`) reports back to the right chat through
its `chat_id`. That field used to depend entirely on the model copying it from the "KÊNH HỘI
THOẠI HIỆN TẠI" block. When the model forgot (common for small models or long turns), the result
went to the first Telegram id, or vanished on a machine without Telegram: the top reason for "I
delegated it and never saw anything".

Tools run through the hub, sometimes in another process (Claude Code or Codex calling /hub/mcp
over HTTP), so they cannot read the turn's context variables. The server does know which turns
run on which brain, though. So a chat turn registers when it starts and unregisters when it ends,
and a tool without `chat_id` asks here. It is only filled in when certain: exactly one chat
running on that brain. With two chats at once nothing is guessed and the old warning stays.

Memory only and lock free: every call happens on the server's single event loop."""

from __future__ import annotations

import os
import time
import uuid

# Turns used for GUESSING who delegated. Entries older than TUOI_TOI_DA are swept, since the age of
# an entry does not prove the turn stopped.
_DANG: dict[str, dict] = {}
# Turns that are provably alive: only `ket_thuc` (called from the turn's finally) removes an entry,
# never age. This one, not _DANG, decides whether a turn still holds execution rights.
_LIVE: dict[str, dict] = {}
TUOI_TOI_DA = 3 * 3600  # a turn nobody unregistered for this long is treated as dead


def _brain_key(vault) -> str:
    """A comparable form of a brain path ('' when none was given)."""
    text = str(vault or '').strip()
    if not text:
        return ''
    try:
        return os.path.normcase(os.path.realpath(text))
    except Exception:
        return text


def bat_dau(chat_id: str, vault, msg_id: int = 0, user_text: str = '') -> str:
    """Register a running turn and return the key `ket_thuc` needs to remove exactly this one.

    `msg_id` and `user_text` are the id of the user's message in the session store and their own
    words. The goal tool uses the id to avoid duplicates and the words to check its stated reason;
    a channel that has no id passes 0 and that tool refuses rather than guessing.
    """
    key = uuid.uuid4().hex
    chat = str(chat_id or '').strip()
    if chat:
        message = int(msg_id or 0)
        _DANG[key] = {
            'chat_id': chat,
            'vault': _brain_key(vault),
            'at': time.time(),
            'msg_id': message,
            'user_text': str(user_text or ''),
        }
        _LIVE[key] = {'chat_id': chat, 'msg_id': message}
    return key


def has_turn(chat: str) -> bool:
    """A turn is running in this chat right now (keep-warm never pings a busy chat)."""
    wanted = str(chat or '').strip()
    return bool(wanted) and any(turn.get('chat_id') == wanted for turn in list(_DANG.values()))


def ket_thuc(key: str) -> None:
    """Unregister the turn registered under `key` (unknown keys are ignored)."""
    for registry in (_DANG, _LIVE):
        registry.pop(str(key or ''), None)


def _caller_chat():
    """Who is calling the tool, from the turn context the HOST attached, never from the model.

    None when there is no context at all (the engine could not carry the turn key, or bare
    background work). Otherwise a certain answer: `web:<session>` for a dashboard chat turn, and
    '' for every other kind of turn (Kanban, reminders, teams, chatbots, Telegram...), which keep
    exactly the chat_id the model passed, as naota_schedule does.

    A background job of an order once created a reminder, the tool guessed the only running chat,
    and the reminder card landed in an unrelated conversation. A turn that knows who it is must
    never borrow somebody else's chat.
    """
    try:
        from turn_context import current

        context = current()
    except Exception:  # noqa: BLE001 - unreadable context counts as no context
        context = None
    return _chat_of(context) if context else None


def _chat_of(context: dict) -> str:
    """The certain chat id of a turn context: `web:<session>` on the dashboard, '' elsewhere."""
    if context.get('kenh') != 'dashboard':
        return ''
    session = str(context.get('session_id') or context.get('chat_id') or '').strip()
    if session and not session.startswith('web:'):
        return 'web:' + session
    return session


def _background_running(vault) -> bool:
    """Background work (loop, reminder, Kanban job) is running on this brain right now.

    A call without turn context may then come from that very job, so nothing is guessed.
    `memory_control.background_writer` is where all three runners mark themselves.
    """
    try:
        from memory_control import background_active

        return background_active(vault)
    except Exception:  # noqa: BLE001 - unknown means no background work to fence off
        return False


def _sweep(now: float) -> None:
    """Drop guessing entries older than TUOI_TOI_DA."""
    moment = now or time.time()
    expired = [key for key, turn in _DANG.items() if moment - turn['at'] > TUOI_TOI_DA]
    for key in expired:
        _DANG.pop(key, None)


def _turns_on(vault) -> list:
    """Registered turns that may belong to `vault` (an entry or a query without brain matches all)."""
    brain = _brain_key(vault)
    return [
        turn for turn in _DANG.values() if not brain or not turn['vault'] or turn['vault'] == brain
    ]


def doan_chat_id(vault, now: float = 0.0) -> str:
    """The chat_id of the ONE chat running on this brain, '' when that is not certain.

    A turn with context uses it, no guess. Without context, while the brain runs background work,
    nothing is guessed either: the result had better go to the inbox and Naota Core than into the
    chat of someone who never delegated anything.
    """
    caller = _caller_chat()
    if caller is None and not _background_running(vault):
        _sweep(now)
        chats = {turn['chat_id'] for turn in _turns_on(vault)}
        caller = next(iter(chats)) if len(chats) == 1 else ''
    return caller or ''


def doan_luot(vault, now: float = 0.0):
    """The ONE turn running on this brain as {chat_id, msg_id, user_text}, None when unsure.

    Stricter than `doan_chat_id`: it needs exactly one turn, not just one chat, because the goal
    tool must know which MESSAGE it answers. The same fence applies: background turns never borrow
    a chat turn.
    """
    caller = _caller_chat()
    fenced = caller == '' or (caller is None and _background_running(vault))
    if not fenced:
        _sweep(now)
    turns = [] if fenced else _turns_on(vault)
    return _public_view(turns[0]) if len(turns) == 1 else None


def _public_view(turn: dict) -> dict:
    return {
        'chat_id': turn['chat_id'],
        'msg_id': int(turn.get('msg_id') or 0),
        'user_text': turn.get('user_text') or '',
    }


def dang_chay(chat: str, msg_id: int) -> bool:
    """Whether the turn of exactly this message (chat plus message id) still runs in this process.

    Resonance uses it to know whether a chat turn still holds its hand-off rights. It reads the
    live registry, which only loses an entry when the turn really ends (`ket_thuc` in a finally),
    never by age. After a restart the registry is empty: no turn of the old process still runs.
    """
    wanted = str(chat or '').strip()
    message = int(msg_id or 0)
    return bool(wanted and message) and any(
        turn['chat_id'] == wanted and turn['msg_id'] == message for turn in _LIVE.values()
    )


def loi_cua_luot(chat_id: str, msg_id: int, vault) -> str | None:
    """The user's words for exactly this turn (chat, message id and brain), or None when gone.

    It is looked up by the key the turn context carries, unlike `doan_luot` which guesses the
    brain's only turn, so two turns running side by side never read each other's words.
    """
    chat = str(chat_id or '').strip()
    message = int(msg_id or 0)
    if not (chat and message):
        return None
    words = (
        str(turn.get('user_text') or '')
        for turn in _turns_on(vault)
        if turn['chat_id'] == chat and int(turn.get('msg_id') or 0) == message
    )
    return next(words, None)
