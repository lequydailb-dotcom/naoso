"""Push inbox changes to the open dashboard pages the moment they happen.

SQLite triggers in the conversation store record every changed chat in a log
(`conversations.changes_since`), whoever wrote it and from which channel. A background loop
polls that log roughly every second (a cheap local read) and, when something moved, sends
`{"type": "conversations_changed", "ids": [...], "all": bool}` over the dashboard socket.
The Conversations page then reloads just what it needs instead of polling on a timer; a slow
safety refresh still covers state that only changes with the clock.

With no page connected the loop only advances its mark, so a page that opens later begins
from its own full load and is not flooded with old events."""

import asyncio
from collections.abc import Awaitable, Callable
from sys import stderr

import conversations

POLL_INTERVAL_S = 1.0
# Above this many changed chats in a single poll the event asks for a full reload.
ID_LIMIT = 200
EVENT_TYPE = 'conversations_changed'

Publisher = Callable[[dict], Awaitable[None]]
ClientCheck = Callable[[], bool]


def _log_problem(what: str, exc: BaseException) -> None:
    print(f'[inbox live] {what}: {type(exc).__name__}: {exc}', file=stderr)


def _latest_rev() -> Awaitable[int]:
    return asyncio.to_thread(conversations.change_rev)


async def _guarded(action: Callable[[], Awaitable[int]], what: str, fallback: int) -> int:
    """Await `action()`; on any ordinary error log it and hand back `fallback`.

    Cancellation is a BaseException, so it is never swallowed here."""
    try:
        return await action()
    except Exception as exc:  # noqa: BLE001
        _log_problem(what, exc)
        return fallback


def _nudge_chat(bot: str, chat: str) -> None:
    """Reply-policy hook: flag one chat as changed so its open pages refresh."""
    if not (bot and chat):
        return
    conversations.touch_chat(bot, chat)


def install_hooks():
    """Wire stores kept outside the conversation database into the change log."""
    try:
        import chatbot_reply_policy_store as policy_store

        policy_store.on_change = _nudge_chat
    except Exception as exc:  # noqa: BLE001 - the safety refresh still catches the page up
        _log_problem('reply decision hook not set', exc)


async def step(seen: int, publish: Publisher, has_clients: ClientCheck) -> int:
    """Run a single poll after mark `seen`; return the mark to use next time."""
    if has_clients():
        delta = await asyncio.to_thread(conversations.changes_since, seen, ID_LIMIT)
        whole = bool(delta['all'])
        if whole or delta['ids']:
            event = {'type': EVENT_TYPE, 'ids': delta['ids'], 'all': whole, 'rev': delta['rev']}
            await publish(event)
        return int(delta['rev'])
    # Nobody is watching: skip ahead so a later page starts clean.
    return await _latest_rev()


async def run(publish: Publisher, has_clients: ClientCheck, tick: float = POLL_INTERVAL_S) -> None:
    """Endless server loop started once at boot; a failing poll is logged and retried."""
    install_hooks()
    mark = await _guarded(_latest_rev, 'change log not readable', 0)
    while True:
        await asyncio.sleep(tick)
        previous = mark
        mark = await _guarded(lambda: step(previous, publish, has_clients), 'tick failed', previous)
