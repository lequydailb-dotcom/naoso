"""Wake-ups from naota-zalo so a personal Zalo account is read when a message lands, not by polling.

Background (owner, 2026-11-10): "send it over when a message comes in; no timed scans, some days
nothing arrives". naota-zalo already hears Zalo in real time, yet Naota used to learn about new
messages only by calling `zalo_get_messages` for every account every 20 seconds, all day long.

The flow (naota-zalo 1.10.0, `src/mcp/live-push.js`):
  - `mcp_store.resolved()` hands each stdio `zalo` connection two environment variables: the local
    URL `POST /zalo/push?conn=<id>` and a bearer token.
  - naota-zalo posts a wake-up there whenever its live buffer changes or its Zalo link goes up or
    down. Messages never travel this way; the read loop still fetches them through the MCP tool.
  - The read loop (`zalo_personal_channel._vong`) reads an account straight away when a wake-up is
    waiting and leaves a pushing account with nothing waiting completely alone. If every account
    pushes and no turn is on hold the loop stops ticking and sleeps until
    `zalo_personal_channel.wake()` (a wake-up, a naota-zalo exit, a held turn, a bot or link change).

An account counts as pushing only on evidence: a wake-up from the MCP session that is alive right
now (`note` keeps that session's epoch). An old naota-zalo that ignores the variables, a process
that has died, or a Naota bound where 127.0.0.1 cannot reach it never produces that evidence, so the
account just stays on its timer.

A fresh token is drawn for every server process. A naota-zalo surviving from an earlier run still
holds the previous token, gets refused, and cannot mark the new session as pushing."""

import hmac
import os
import secrets
import time

PATH = '/zalo/push'
EVENTS = ('ready', 'messages', 'connected', 'disconnected')

_BEARER_PREFIX = 'bearer '
_DEFAULT_PORT = 7777
_VERSION_MAX = 40
_PROCESS_TOKEN = secrets.token_urlsafe(32)
# connection id -> epoch, at, seq, pending, events, connected (bool or None), version
_by_conn: dict[str, dict] = {}


def _key(conn_id) -> str:
    return str(conn_id or '').strip()


def enabled() -> bool:
    """False when `NAOTA_ZALO_PUSH=0`: then naota-zalo gets nothing and every account polls as before."""
    switch = os.environ.get('NAOTA_ZALO_PUSH', '')
    return switch.strip() != '0'


def _hub_port() -> int:
    # Mirrors mcp_hub.hub_port without importing it: mcp_store imports this module.
    raw = os.getenv('NAOTA_PORT', str(_DEFAULT_PORT))
    try:
        return int(raw)
    except ValueError:
        return _DEFAULT_PORT


def env_for(conn_id: str | None) -> dict:
    """Environment for one connection's naota-zalo, or {} with push off.

    Both values stay fixed for this server's lifetime, so two callers never see different MCP
    session identities because of them."""
    from urllib.parse import quote

    conn = _key(conn_id)
    if conn and enabled():
        url = 'http://127.0.0.1:%d%s?conn=%s' % (_hub_port(), PATH, quote(conn, safe=''))
        return dict(NAOTA_ZALO_PUSH_URL=url, NAOTA_ZALO_PUSH_TOKEN=_PROCESS_TOKEN)
    return dict()


def token_ok(authorization: str | None) -> bool:
    """Does this Authorization header hold the token of the current process?"""
    header = str(authorization or '').strip()
    prefix_len = len(_BEARER_PREFIX)
    offered = header[prefix_len:].strip()
    return header[:prefix_len].lower() == _BEARER_PREFIX and hmac.compare_digest(
        offered.encode('utf-8'), _PROCESS_TOKEN.encode('utf-8')
    )


def note(conn_id: str | None, body: dict | None, epoch: int, now: float | None = None) -> dict:
    """Store one wake-up and return a copy of the connection's state.

    `epoch` identifies the MCP session alive for this connection at this moment (0 when none).
    """
    payload = body if isinstance(body, dict) else {}
    record = _by_conn.setdefault(_key(conn_id), {'seq': 0, 'connected': None, 'version': ''})
    version = payload.get('version') or record.get('version') or ''
    record.update(
        epoch=int(epoch or 0),
        at=time.time() if now is None else float(now),
        seq=int(record.get('seq') or 0) + 1,
        pending=True,
        events=[name for name in payload.get('events') or [] if name in EVENTS],
        version=str(version)[:_VERSION_MAX],
    )
    link_up = payload.get('connected')
    if isinstance(link_up, bool):
        record['connected'] = link_up
    return dict(record)


def active(conn_id: str | None, epoch: int | None) -> bool:
    """True when the latest wake-up of this connection came from the MCP session alive now."""
    record = _by_conn.get(_key(conn_id))
    usable = bool(enabled() and record and epoch)
    return usable and int(record.get('epoch') or 0) == int(epoch)


def pending(conn_id: str | None) -> bool:
    record = _by_conn.get(_key(conn_id)) or {}
    return bool(record.get('pending'))


def take(conn_id: str | None) -> bool:
    """Consume a waiting wake-up, reporting whether there was one.

    Call it just BEFORE reading: a wake-up landing during that read stays pending for the next pass."""
    record = _by_conn.get(_key(conn_id))
    was_waiting = bool(record and record.get('pending'))
    if was_waiting:
        record['pending'] = False
    return was_waiting


def state(conn_id: str | None) -> dict:
    return dict(_by_conn.get(_key(conn_id)) or {})


def forget(conn_id: str = '') -> None:
    """Clear one connection (removed, or in tests), or everything when no id is given."""
    if not conn_id:
        _by_conn.clear()
        return
    _by_conn.pop(str(conn_id).strip(), None)
