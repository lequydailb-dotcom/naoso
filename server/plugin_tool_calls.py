"""``ctx.call_tool(name, args)``: lets a plugin call another tool that Naota lists.

A plugin tool or a webhook event handler can call, by name, any tool the hub lists (Naota's own tools, the tools of
a connection, the tools of another enabled plugin). The call travels the same guarded road as a call made by an AI:
permission guard, the connection's own limit, rate limit, audit and plugin hooks. A name missing from the hub list
is refused; nothing is looked up anywhere else.

Such a call runs at the run's own level, the weaker of two: the level the plugin runs at (the session's mode or the
webhook's level) and the level the running tool or handler declared (``min_mode``, or the op's level). A plugin that
declared ``readonly`` can never send a message through another tool, whichever session runs it, and a nested call
never climbs above the call that wraps it. Outside a tool or handler call (an HTTP route, a thread the plugin
started on its own) the level is read-only.

Inside a gated Team step (team_gate.py) a nested call keeps the step's ``gated`` hub level, so an outside action
waits for the owner to approve that exact call, just like the step's own calls; a plugin that declared less than
``full`` can only read there. The plugin gets the tool's real result, never the shortened view or the DELIVERY line
meant for a model, and a nested send is not counted as the bot turn's own send (send_receipt).
"""

from __future__ import annotations

import asyncio
import contextvars
import re
from typing import Any, Optional

# a tool calling a tool calling a tool; any deeper is treated as a loop and stopped
DEPTH_MAX = 3
TIMEOUT_S = 150.0
_LEVEL_ORDER = ('readonly', 'safe', 'full')
_HUB_MODE = {'readonly': 'suggest', 'safe': 'auto', 'full': 'full'}
_TOOL_NAME = re.compile(r'^[A-Za-z][A-Za-z0-9_.-]{0,127}$')
# the discovery tools themselves cannot be called this way
_META_TOOLS = ('naota_run_tool', 'naota_search_tools')
# turns Naota runs itself rather than someone writing to a bot; plugin calls there see the owner's tools
_INTERNAL_TURNS = ('background', 'loop', 'team', 'scout')
_OUTSIDE_RUN = {'perm': 'readonly', 'depth': 0}

_RUN: contextvars.ContextVar = contextvars.ContextVar('naota_plugin_run', default=None)


def _rank(level: str) -> int:
    return _LEVEL_ORDER.index(level) if level in _LEVEL_ORDER else 0


def _weaker(first: str, second: str) -> str:
    return second if _rank(second) < _rank(first) else first


def _current_loop():
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def bind(mode: str, declared: str) -> contextvars.Token:
    """Mark the code that runs next as a plugin call made at ``mode`` (a hub mode or a webhook level) by code that
    declared ``declared`` (readonly, safe or full). Pass the returned token to ``reset`` afterwards."""
    import mcp_catalog
    import team_gate

    ceiling = declared if declared in _LEVEL_ORDER else 'readonly'
    perm = _weaker(mcp_catalog.effective_perm('full', mode), ceiling)
    gated = str(mode or '').strip().lower() == team_gate.HUB_MODE
    depth = 1
    outer = _RUN.get()
    if outer:
        # a nested call can only narrow what the surrounding call allows
        perm = _weaker(perm, outer['perm'])
        ceiling = _weaker(ceiling, outer.get('ceiling') or 'readonly')
        gated = gated or bool(outer.get('gated'))
        depth += int(outer.get('depth') or 0)
    frame = {
        'perm': perm,
        'ceiling': ceiling,
        'gated': gated,
        'depth': depth,
        'loop': _current_loop(),
    }
    return _RUN.set(frame)


def reset(token: contextvars.Token) -> None:
    _RUN.reset(token)


def _hub_mode(run: dict) -> str:
    """Hub level for a nested call. A gated Team step stays gated so its approval gate judges every outside action;
    ``auto`` there would let through a write the step itself may only make once the owner approves it."""
    if not run.get('gated'):
        return _HUB_MODE[run['perm']]
    import team_gate

    if run.get('ceiling') == 'full':
        return team_gate.HUB_MODE
    return _HUB_MODE['readonly']


def _for_bot() -> bool:
    """True when someone other than the owner steers this turn (a customer bot), so owner-only tools stay hidden."""
    import turn_context

    turn = turn_context.current()
    if not turn or turn.get('la_chu'):
        return False
    return turn.get('kenh') not in _INTERNAL_TURNS


def _refusal(name: str, args: Any, run: dict) -> Optional[str]:
    if not _TOOL_NAME.match(name) or name in _META_TOOLS:
        return f'ERROR: call_tool needs the name of a tool Naota lists, not {name!r}'
    if args is not None and not isinstance(args, dict):
        return 'ERROR: call_tool arguments must be a dict'
    if int(run.get('depth') or 0) >= DEPTH_MAX:
        return f'ERROR: call_tool is nested more than {DEPTH_MAX} deep: stopped'
    return None


async def call(
    name: Any,
    args: Any,
    vault_root: Optional[str],
    run: Optional[dict] = None,
    for_bot: Optional[bool] = None,
) -> str:
    """The tool's answer as text, or "ERROR: ..." when the call is refused or fails."""
    frame = run or _RUN.get() or _OUTSIDE_RUN
    tool = str(name or '')
    refused = _refusal(tool, args, frame)
    if refused:
        return refused
    import mcp_client
    import mcp_hub
    import tool_result_shaper

    mode = _hub_mode(frame)
    bot_turn = _for_bot() if for_bot is None else for_bot
    _tools, route = await mcp_hub.discover_all(
        mode,
        vault_root=vault_root,
        include_plugins=True,
        tool_allowlist=('*',),
        for_bot=bot_turn,
    )
    if tool not in route:
        return f"ERROR: no tool '{tool}' is available at this permission level ({mode})"
    with tool_result_shaper.internal_results():
        answer = await mcp_client.call_route(route, tool, dict(args or {}))
    return str(answer)


def call_sync(name: Any, args: Any, vault_root: Optional[str], timeout: float = TIMEOUT_S) -> str:
    """``call()`` for a plain synchronous handler running in a worker thread, such as a webhook event handler."""
    frame = _RUN.get()
    home_loop = (frame or {}).get('loop')
    if home_loop is None or home_loop.is_closed():
        return 'ERROR: call_tool_sync works only inside a plugin tool or handler call'
    if _current_loop() is home_loop:
        return "ERROR: this handler runs on the server's event loop: make it async and use await ctx.call_tool(...)"
    pending = asyncio.run_coroutine_threadsafe(
        call(name, args, vault_root, frame, _for_bot()), home_loop
    )
    try:
        return pending.result(timeout)
    except Exception as exc:
        pending.cancel()
        return f'ERROR: call_tool did not finish: {type(exc).__name__}'
