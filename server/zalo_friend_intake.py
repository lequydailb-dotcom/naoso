"""Friend-request intake for a personal Zalo account: accept pending requests and keep the note
each one carries.

The owner asked for this so the bot can read what a person wrote when asking to be friends
("I am Lan, mother of An, class 2K10"): someone who has already introduced themselves should not
be asked again, someone who has not should be. Zalo only keeps that note while the request is
pending; once it is accepted anywhere, the chat opens with a plain "you are now friends" line and
the note is gone for good, so the inbox and the bot would never see it otherwise.

Per account whose bot on duty has `nhan_ket_ban` turned on (off by default, see chatbot_store):

* every `POLL_SECONDS` (an hour, so at most 24 calls a day per account, as the owner chose) the
  received requests are listed with `friend recommendations` (items of recommType 2);
* the oldest are accepted with `friend accept`, up to `MAX_PER_ROUND` per round and `ACCEPT_GAP`
  seconds apart;
* each note is written to the inbox as that person's first message, under a message id fixed per
  request so a repeat never writes it twice, and handed to the bot as if the person had sent it.
  The bot's own rules take it from there: a full introduction is acknowledged, a partial one or a
  missing one makes the bot ask for the rest.

Safeguards so the rest of the account is never harmed:

* A round runs in its own task, at most one per account (`start_round`), never inside the read
  loop. That loop also releases the 5-second customer wait and the owner-silence hold for every
  account, so a slow Zalo must not stall it. One CLI call may take `CLI_TIMEOUT` seconds, a whole
  round `ROUND_TIMEOUT`.
* Nothing is accepted outside the bot's active hours (the bot would stay silent and the event would
  grow older than `TUOI_TOI_DA`, so the promised reply would never come), nor when the bot answers
  only chosen people (that would let a stranger in under the owner's name just to sit in the
  approval queue). Such requests simply stay pending.
* The first refused accept ends the round and that person is left alone for `FAIL_BACKOFF`
  seconds, doubled on each failure; after `MAX_FAILS` failures they are left alone until Naota
  restarts. People being skipped do not use up `MAX_PER_ROUND`, so one bad request neither blocks
  the newer ones nor costs a Zalo call every round forever.
* Both CLI commands exist in every naota-zalo release from v1.0.0 (Naota pins v1.11.0, see
  `zalo_cli.CLI_PACKAGE`). If the CLI still answers "unknown command", intake pauses for
  `UNSUPPORTED_WAIT`.

All calls share the account's session (`zalo_cli.run_cli` with the connection's HOME).
"""

from __future__ import annotations

import asyncio
import sys
import time
from contextlib import suppress
from typing import Any, Dict, List, Tuple

import conversations
import localefmt
import zalo_cli

# One look per account per hour, so no more than 24 calls a day.
POLL_SECONDS = 3600
# Seconds allowed for a single CLI call; run_cli's own default of 120 is sized for file uploads.
CLI_TIMEOUT = 20
# Hard limit for a whole round.
ROUND_TIMEOUT = 120
# Requests accepted in one round; anything beyond waits for the next.
MAX_PER_ROUND = 10
# Pause between two accepts so a burst of requests does not look scripted.
ACCEPT_GAP = 3
# How long a refused person is skipped, doubling with every further refusal.
FAIL_BACKOFF = 600
# Refusals after which the person is skipped until the next restart.
MAX_FAILS = 3
# When the CLI does not know a command, wait this long before trying again.
UNSUPPORTED_WAIT = 6 * 3600
# Characters kept from the request note (it is untrusted text from a stranger).
MAX_INTRO = 500
# Characters kept from the display name.
MAX_NAME = 100
# zca-js FriendRecommendationsType.ReceivedFriendRequest.
RECEIVED_REQUEST = 2

# conn_id -> {'next': when the account is due, 'gap': seconds between looks}
_poll: Dict[str, Dict[str, float]] = {}
# (conn_id, uid) -> {'n': refusals so far, 'until': skipped until this time}
_fails: Dict[Tuple[str, str], Dict[str, float]] = {}
# conn_id -> the round task currently running for it
_tasks: Dict[str, 'asyncio.Task'] = {}


def _clock(now: float | None) -> float:
    return time.time() if now is None else now


def _duty_config(account: str) -> dict | None:
    """Settings of the bot on duty for this account, or None when there is no such bot."""
    import zalo_personal_channel as personal

    transport = personal._BOTS.get(str(account))
    read_config = getattr(transport, 'cfg_fn', None)
    return (read_config() or {}) if callable(read_config) else None


def _audience(config: dict, store) -> str:
    # Mirrors chatbot_runtime._audience_cua: an absent key means the default, an invalid value
    # means the narrowest audience.
    chosen = config['audience'] if 'audience' in config else store.AUDIENCE_DEFAULT
    return chosen if chosen in store.AUDIENCE else store.AUDIENCE_HEP_NHAT


def why_not(conn_id: str, luc: Any = None) -> str:
    """The reason intake must not run for this account now, or '' when it may.

    One of: no_bot, off, chosen_only, high_level, off_hours."""
    import chatbot_store as store

    try:
        config = _duty_config(conn_id)
    except Exception:  # noqa: BLE001 - a broken bot setting must never break the read loop
        config = None
    if config is None:
        return 'no_bot'
    if not store.clean_bat(config.get('nhan_ket_ban')):
        return 'off'
    if _audience(config, store) == 'chon':
        return 'chosen_only'
    # An accepted request lets a stranger talk to this bot. At the levels that take real outside
    # actions that stranger would be steering those tools (review of #657), so the bot has to be
    # lowered first.
    if str(config.get('muc_quyen') or '') in store.MUC_NANG:
        return 'high_level'
    return '' if store.trong_gio_truc(config.get('gio_truc'), luc) else 'off_hours'


def enabled_for(conn_id: str, luc: Any = None) -> bool:
    """True when intake may run for this account now: turned on, not limited to chosen people,
    and inside active hours."""
    return why_not(conn_id, luc) == ''


def due(conn_id: str, now: float | None = None) -> bool:
    entry = _poll.get(str(conn_id)) or {}
    return _clock(now) >= float(entry.get('next') or 0)


def _plan_next(account: str, now: float, wait: float | None = None) -> None:
    """Set when this account is looked at again: `wait` seconds from `now`, or POLL_SECONDS."""
    entry = _poll.setdefault(str(account), {'gap': POLL_SECONDS, 'next': 0.0})
    entry['gap'] = POLL_SECONDS
    entry['next'] = now + (wait if wait is not None else POLL_SECONDS)


def skipped(conn_id: str, uid: str, now: float | None = None) -> bool:
    """True while this person is being left alone after refused accepts."""
    record = _fails.get((str(conn_id), str(uid)))
    if not record:
        return False
    return record['n'] >= MAX_FAILS or _clock(now) < record['until']


def _remember_refusal(account: str, uid: str, when: float) -> None:
    record = _fails.setdefault((str(account), str(uid)), {'n': 0, 'until': 0.0})
    record['n'] += 1
    record['until'] = when + FAIL_BACKOFF * 2 ** (record['n'] - 1)


def _request_time(info: dict) -> float:
    with suppress(TypeError, ValueError):
        return float(info.get('recommTime') or 0)
    return 0.0


def received_requests(data: object) -> List[dict]:
    """Requests waiting for this account's answer as [{uid, name, message, time}], oldest first."""
    entries = data.get('recommItems') if isinstance(data, dict) else None
    pending = []
    for entry in entries or []:
        info = (entry or {}).get('dataInfo') or {}
        uid = str(info.get('userId') or '').strip()
        # Type 1 is Zalo suggesting someone, not a person asking.
        if uid and info.get('recommType') == RECEIVED_REQUEST:
            display = info.get('displayName') or info.get('zaloName') or ''
            note = (info.get('recommInfo') or {}).get('message') or ''
            pending.append(
                {
                    'uid': uid,
                    'name': str(display).strip()[:MAX_NAME],
                    'message': str(note).strip()[:MAX_INTRO],
                    'time': _request_time(info),
                }
            )
    return sorted(pending, key=lambda request: request['time'])


def intro_text(message: str | None) -> str:
    """The line that reaches the inbox and the bot for one accepted request, in the owner's
    interface language."""
    note = str(message or '').strip()[:MAX_INTRO]
    if not note:
        return localefmt.chu(
            '[Vừa kết bạn, người này không kèm lời nhắn giới thiệu]',
            '[Just became friends, this person sent no introduction]',
        )
    return localefmt.chu(
        '[Lời nhắn kèm lời mời kết bạn, nick vừa chấp nhận] {msg}',
        '[Message sent with the friend request, just accepted] {msg}',
        msg=note,
    )


def intro_event(conn: dict, req: dict, now: float | None = None) -> dict:
    """The note as an inbox event, shaped like `zalo_personal_channel.chuan_hoa_tin` output."""
    import zalo_personal_channel as personal

    received_at = _clock(now)
    stamp = int(req.get('time') or 0) or int(received_at)
    note = str(req.get('message') or '')[:MAX_INTRO]
    person = req['uid']
    event = dict(
        channel=personal.KENH,
        account_id=conn['id'],
        account_name=conn.get('label') or 'Zalo',
        bot_id='',
        external_chat_id=person,
        chat_type='private',
        chat_title='',
        sender_type='customer',
        sender_id=person,
        sender_name=str(req.get('name') or '')[:MAX_NAME],
        message_type='text',
        text=intro_text(note),
    )
    # Fixed per request, so a retry or a restart finds the message already stored.
    event['external_message_id'] = f'friendreq-{person}-{stamp}'
    event['created_at'] = received_at
    event['metadata'] = {'friend_request': True, 'intro': note}
    return event


def _cli_lacks_command(error: str) -> bool:
    text = str(error or '').lower()
    return any(marker in text for marker in ('unknown command', 'unknown option'))


async def _accept_batch(conn: dict, session: dict, batch: List[dict], tally: dict) -> None:
    """Accept `batch` in order, stopping at the first refusal or when the round runs long."""
    import zalo_personal_channel as personal

    account = str(conn['id'])
    began = time.monotonic()
    for position, request in enumerate(batch):
        if position > 0:
            # Better to leave the rest for next time than to hit the hard limit.
            if time.monotonic() - began > ROUND_TIMEOUT / 2:
                return
            await asyncio.sleep(ACCEPT_GAP)
        # The owner can switch intake off, or active hours can end, while a round runs.
        if not enabled_for(account):
            return
        person = request['uid']
        accepted, _reply, error = await zalo_cli.run_cli(
            session, ['friend', 'accept'], [person], timeout=CLI_TIMEOUT
        )
        if not accepted:
            # A blocked or rate-limited account refuses every accept, and trying ten times a
            # round only makes it worse: this person waits and the rest go next round. Timeouts
            # end up here as well; if Zalo accepted anyway, the request and its note are gone
            # next round, exactly as when the owner accepts on the phone.
            _remember_refusal(account, person, time.time())
            tally['failed'] += 1
            print(
                f'[zalo-friend {conn.get("label")}] accept {person} failed: {error}',
                file=sys.stderr,
            )
            return
        _fails.pop((account, person), None)
        tally['accepted'] += 1
        event = intro_event(conn, request)
        stored = conversations.ghi_su_kien(event)
        if stored.get('ok') and not stored.get('trung'):
            tally['recorded'] += 1
            personal._giao_cho_bot(conn, event)


async def run_once(conn: dict, now: float | None = None) -> Dict[str, Any]:
    """One round for one account. Returns the counts, with `error` when Zalo could not be read,
    and schedules the next round."""
    account = str(conn['id'])
    started = _clock(now)
    # Provisional, so a round that dies halfway is not retried straight away.
    _plan_next(account, started, wait=POLL_SECONDS)
    session = {'home': zalo_cli.home_of(conn)}
    if not session['home']:
        _plan_next(account, started)
        return {'error': 'no session folder'}
    listed, data, error = await zalo_cli.run_cli(
        session, ['friend', 'recommendations'], [], timeout=CLI_TIMEOUT
    )
    if not listed:
        if _cli_lacks_command(error):
            _plan_next(account, started, wait=UNSUPPORTED_WAIT)
            return {'error': error, 'unsupported': True}
        _plan_next(account, started)
        return {'error': error}
    waiting = received_requests(data)
    eligible = [request for request in waiting if not skipped(account, request['uid'], started)]
    tally = dict.fromkeys(('accepted', 'recorded', 'failed'), 0)
    result = {'pending': len(waiting), 'skipped': len(waiting) - len(eligible), **tally}
    await _accept_batch(conn, session, eligible[:MAX_PER_ROUND], result)
    _plan_next(account, started)
    return result


async def _round(conn: dict) -> None:
    tag = f'[zalo-friend {conn.get("label")}]'
    try:
        outcome = await asyncio.wait_for(run_once(conn), ROUND_TIMEOUT)
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        print(f'{tag} round over {ROUND_TIMEOUT}s, stopped', file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - a side job: log it, never let it stop the read loop
        print(f'{tag} error: {type(exc).__name__}: {exc}', file=sys.stderr)
    else:
        if any(outcome.get(key) for key in ('error', 'accepted', 'failed')):
            print(f'{tag} {outcome}', file=sys.stderr)


def running(conn_id: str) -> bool:
    task = _tasks.get(str(conn_id))
    return task is not None and not task.done()


def start_round(conn: dict, now: float | None = None) -> bool:
    """Called by the read loop after a good read. When a round is due and none is running for the
    account, start one in its own task. Returns at once either way; True means one was started."""
    account = str(conn.get('id') or '')
    ready = account and not running(account) and due(account, now) and enabled_for(account)
    if not ready:
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    # The task itself sets the real next time when it finishes.
    _plan_next(account, _clock(now), wait=POLL_SECONDS)
    task = loop.create_task(_round(dict(conn)))
    _tasks[account] = task

    def _forget(finished, key=account):
        if _tasks.get(key) is finished:
            _tasks.pop(key, None)

    task.add_done_callback(_forget)
    return True


def cancel_all() -> None:
    """Cancel every round still running, because the read loop is shutting down."""
    for task in list(_tasks.values()):
        if not task.done():
            task.cancel()
    _tasks.clear()
