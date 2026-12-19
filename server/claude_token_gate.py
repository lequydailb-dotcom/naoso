"""Queue Claude runs only at the moment the token is refreshed, so two chats never knock each other signed out.

The problem (two people sharing one Naota)
------------------------------------------
Naota starts many ``claude`` processes side by side (``_ACTIVE_PROCS`` in claude_cli, ``_ACTIVE`` in
claude_sdk_engine) and nothing lines them up. They all read the same single ``~/.claude/.credentials.json``.

An OAuth refresh token works once: the server consumes it and returns a fresh pair. So when the access token
expires while two people are chatting:

- turn A refreshes first, spends the old refresh token, writes the new pair to the file and carries on;
- turn B still holds the OLD refresh token it read earlier, and the server answers
  "refresh token was already used. Please log out and sign in again".

The losing turn fails while the FILE stays healthy, so the other person notices nothing. That is exactly the
"wife gets signed out, husband is fine" report.

The credentials guard (claude_cli.giu_credentials) cannot help: it handles a broken or missing file, and here the
file is perfect, a token was simply spent first. It also scans every five minutes, far too slow for a race decided
in milliseconds.

The fix
-------
Queue only inside the narrow window where the token is about to expire or already has, judged from ``expiresAt``
in the file (the token itself is never touched, the same rule connect_health follows). Outside that window the
call returns at once and costs nothing. Inside it the first caller goes ahead and later callers wait until
``expiresAt`` moves forward, which means they will start with the new token.

No lock is held for a whole turn: a chat turn can last minutes, and holding a lock that long would make two people
take turns. Only a self-expiring timestamp is kept, so nothing can stay stuck: the worst case is every turn waiting
a few extra seconds and then running anyway.

macOS keeps the token in the Keychain with no file, so ``han_token()`` returns 0, nothing is queued and the old
behaviour stays.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

# "About to expire" means less than this much time left. It is wider than a ``claude`` start-up, so the race is
# caught BEFORE it happens rather than after.
CHUAN_BI_S = 120.0
# A waiting caller gives up waiting after this long and runs anyway: a small race risk beats a frozen chat.
CHO_TOI_DA_S = 30.0
# The "someone is already refreshing" mark lapses after this long, even if that turn died midway.
GIU_TOI_DA_S = 25.0
NHIP_S = 0.4

_MARK_LOCK = threading.Lock()
_MOC_DI_TRUOC = 0.0

# Newer Claude Code builds print this exact text when they lose the refresh race.
_RAW_REFRESH_RACE = 'failed to refresh oauth token: another claude code process is refreshing'
_READ_ERRORS = (OSError, ValueError, TypeError, AttributeError)


def duong_cred() -> Path:
    home = os.environ.get('HOME') or os.path.expanduser('~')
    return Path(home).joinpath('.claude', '.credentials.json')


def _oauth_block() -> dict:
    """The ``claudeAiOauth`` part of the credentials file. Raises one of _READ_ERRORS when unreadable."""
    content = json.loads(duong_cred().read_text(encoding='utf-8')) or {}
    return content.get('claudeAiOauth') or {}


def han_token() -> float:
    """When the access token expires, in epoch SECONDS; 0.0 when the file is missing or unreadable.

    Only the ``expiresAt`` field is read. accessToken and refreshToken are neither used nor sent anywhere, the
    boundary connect_health already drew.
    """
    try:
        expires_ms = float(_oauth_block().get('expiresAt') or 0)
    except _READ_ERRORS:
        return 0.0
    # the file stores milliseconds (13 digits)
    if expires_ms <= 0:
        return 0.0
    return expires_ms / 1000.0


def la_loi_tranh_lam_moi(text: str) -> bool:
    """Whether an error text is the trace of a refresh RACE rather than a real sign-out.

    The marker is "already used": the refresh token was spent first by another turn, so the login itself is fine.
    A bare "could not be refreshed" is deliberately NOT matched, because a genuinely expired session says that too,
    and calling that case "just retry" would hide an error the owner has to fix.
    """
    if 'already used' in (text or '').lower():
        return True
    return la_loi_tho_tranh_lam_moi(text)


def la_loi_tho_tranh_lam_moi(text: str) -> bool:
    """Whether the whole output STARTS with Claude Code's own raw refresh-race message ("Failed to refresh OAuth
    token: another Claude Code process is refreshing"). Anchored at the start, not a substring search, so a reply
    that explains or quotes that error, or any sentence mentioning OAuth or refresh, is not taken for it. The tight
    pattern is no proof of where the text came from; the CLI's structured is_error remains the main signal."""
    return (text or '').lstrip().lower().startswith(_RAW_REFRESH_RACE)


def con_dang_nhap() -> bool:
    """Whether the credentials file still holds a token, which tells a race apart from a real sign-out."""
    try:
        block = _oauth_block()
        return bool(block.get('accessToken') or block.get('refreshToken'))
    except _READ_ERRORS:
        return False


def _leader_mark_expired() -> bool:
    return time.time() - _MOC_DI_TRUOC >= GIU_TOI_DA_S


def _claim_leader() -> bool:
    """Become the caller that refreshes, unless another one did so within GIU_TOI_DA_S."""
    global _MOC_DI_TRUOC
    with _MARK_LOCK:
        if not _leader_mark_expired():
            return False
        _MOC_DI_TRUOC = time.time()
        return True


async def xep_hang() -> str:
    """Call right before starting a ``claude`` process.

    Returns a label for tests and logs: "" (outside the window, nothing done), "di-truoc" (this caller goes first),
    "cho" (a new token arrived, or the leader's mark lapsed) or "het-gio" (gave up waiting).
    """
    expires_at = han_token()
    # an unreadable expiry keeps the old behaviour; a token with time left takes the free fast path
    if expires_at <= 0 or expires_at - time.time() > CHUAN_BI_S:
        return ''
    if _claim_leader():
        return 'di-truoc'
    give_up_at = time.time() + CHO_TOI_DA_S
    while time.time() < give_up_at:
        await asyncio.sleep(NHIP_S)
        if han_token() > expires_at:
            # the leader wrote the new pair, so this caller can go
            return 'cho'
        with _MARK_LOCK:
            lapsed = _leader_mark_expired()
        if lapsed:
            # the leader died midway; stop waiting for it
            return 'cho'
    return 'het-gio'
