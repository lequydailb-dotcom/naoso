"""Personal Zalo friend intake (server/zalo_friend_intake.py): accept requests, keep their intro text.

    python tests/run.py zalo_ket_ban      (offline: the CLI and the MCP are both faked)

Why this exists: the note a person types into a friend request lives only as long as the request is
pending, so until intake read it nobody ever saw it. Now the bot accepts the request, stores the note,
skips the "who are you" question for people who already said, and asks the ones who did not.

Also pinned here: each round is its own task and cannot stall the read loop; a refused accept backs
off rather than blocking newer requests; polling happens hourly; nothing is accepted outside active
hours or for a bot limited to chosen people; intro text is length capped; Inbox wording follows the
interface language; and the bot form only shows the switch when a personal Zalo account is picked.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import datetime
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zpkb-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channels  # noqa: E402,F401
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import localefmt  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_friend_intake as fi  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

ACCOUNT = 'zalo-1'
SESSION_HOME = '/state/zalo-a'
CONNECTION = {
    'id': ACCOUNT,
    'label': 'Lớp Toán Mẫu',
    'connector_id': 'zalo',
    'env': {'HOME': SESSION_HOME},
}
RECOMMENDATIONS = ['friend', 'recommendations']
ACCEPT = ['friend', 'accept']

cli_calls = []  # (command, positionals, home, timeout) for each fake CLI call
bot_turns = []  # (text, meta) for each turn handed to the bot
mcp_sends = []
read_count = [0]  # how many zalo_get_messages calls the read loop made
fake_zalo = {'requests': [], 'accept_fail': set(), 'stall': 0.0, 'raise': False}
problems = []


def assert_that(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        problems.append(label)


def friend_request(uid, name, message, sent_at, kind=2):
    info = {'userId': uid, 'displayName': name, 'recommType': kind, 'recommTime': sent_at}
    info['recommInfo'] = {'message': message}
    return {'dataInfo': info}


async def fake_run_cli(conn, command, positionals=None, options=None, timeout=120):
    cli_calls.append((list(command), list(positionals or []), conn.get('home'), timeout))
    if fake_zalo['raise']:
        raise RuntimeError('CLI exploded')
    stall = fake_zalo['stall']
    if stall:
        # Mirrors zalo_cli.run: the process dies at `timeout` and a timeout error is returned.
        await asyncio.sleep(min(stall, timeout))
        fake_zalo['stall_done'] = fake_zalo.get('stall_done', 0) + 1
        if stall >= timeout:
            return False, None, f'Zalo quá {timeout} {zalo_cli.TIMEOUT_MARK}'
    if command == RECOMMENDATIONS:
        return True, {'recommItems': list(fake_zalo['requests'])}, ''
    if command == ACCEPT:
        uid = (positionals or [''])[0]
        if uid in fake_zalo['accept_fail']:
            return False, None, 'Zalo từ chối'
        fake_zalo['requests'] = [
            item for item in fake_zalo['requests'] if item['dataInfo']['userId'] != uid
        ]
        return True, {'ok': True}, ''
    return False, None, 'unexpected'


async def fake_mcp(conn, tool, args):
    if tool == 'zalo_send_message':
        mcp_sends.append(dict(args))
        return {'success': True}
    if tool == 'zalo_list_threads':
        return {'threads': []}
    if tool == 'zalo_get_messages':
        read_count[0] += 1
        return {'messages': [], 'nextCursor': '1'}
    return {}


zalo_cli.run_cli = fake_run_cli
fi.ACCEPT_GAP = 0
zc._ket_noi = lambda: [dict(CONNECTION)]
zc._goi = fake_mcp
real_channel_start = zc.start
zc.start = lambda: True


async def record_turn(text, meta, progress):
    bot_turns.append((text, dict(meta)))
    return {'text': 'Dạ em đã nhận được thông tin rồi ạ.', 'files': []}


def transport_for(cfg):
    return zp.Transport(ACCOUNT, [], record_turn, cfg_fn=lambda: cfg)


def started_transport(cfg):
    transport = transport_for(cfg)
    transport.start()
    return transport


def hour_window_two_hours_ahead():
    start_hour = (localefmt.now().hour + 2) % 24
    return {'tu': f'{start_hour:02d}:00', 'den': f'{(start_hour + 1) % 24:02d}:00'}


async def flush_gathered():
    zc.xa_hang_cho(ACCOUNT, time.time() + 30)
    await asyncio.sleep(0.3)


def inbox_texts(uid):
    """Texts stored in the Inbox for the chat with `uid`, or None when there is no such chat."""
    listing = conversations.danh_sach(limit=50)
    chats = (listing.get('items') if isinstance(listing, dict) else listing) or []
    match = next((chat for chat in chats if chat.get('external_chat_id') == uid), None)
    if match is None:
        return None
    return [msg.get('text') for msg in conversations.tin_nhan(match['id'], limit=20) or []]


def reset_round_state():
    fi._poll.clear()
    fi._fails.clear()
    cli_calls.clear()
    fake_zalo.update({'accept_fail': set(), 'stall': 0.0, 'raise': False, 'stall_done': 0})


def make_due():
    fi._poll[ACCOUNT]['next'] = 0


async def one_round():
    """Start a round exactly as the read loop does, then wait for its task to finish."""
    launched = fi.start_round(dict(CONNECTION))
    task = fi._tasks.get(ACCOUNT)
    if task:
        await task
    return launched


def accepted_uids():
    return [call[1][0] for call in cli_calls if call[0] == ACCEPT]


def recommendation_calls():
    return [call for call in cli_calls if call[0] == RECOMMENDATIONS]


async def run_read_loop(seconds):
    """Let the real read loop (`_vong`) run with a fast beat for `seconds`; return its read count."""
    saved_beats = (zc.NHIP, zc.NHIP_NHANH)
    zc.NHIP, zc.NHIP_NHANH = 0.1, 0.05
    read_count[0] = 0
    try:
        zc._TT.pop(ACCOUNT, None)
        real_channel_start()
        await asyncio.sleep(seconds)
    finally:
        zc.stop()
        zc.NHIP, zc.NHIP_NHANH = saved_beats
    return read_count[0]


def setting_switch():
    bot_id, error = chatbot_store.create_bot(
        {'name': 'Bot', 'agent_slug': 'tro-ly', 'brain': 'b', 'channel': 'zalo_personal'}
    )
    assert_that(
        "a new bot starts with intake OFF (accepting friends acts in the owner's name)",
        not error and chatbot_store.get_bot(bot_id).get('nhan_ket_ban') is False,
        error,
    )
    chatbot_store.update_bot(bot_id, {'nhan_ket_ban': '1'})
    assert_that('the form can switch it on', chatbot_store.get_bot(bot_id)['nhan_ket_ban'] is True)
    chatbot_store.update_bot(bot_id, {'nhan_ket_ban': '0'})
    assert_that('and off again', chatbot_store.get_bot(bot_id)['nhan_ket_ban'] is False)
    assert_that(
        'the Transport reads the setting live',
        transport_for({'nhan_ket_ban': True}).nhan_ket_ban()
        and not transport_for({}).nhan_ket_ban()
        and transport_for({'nhan_ket_ban': '1'}).nhan_ket_ban(),
    )


def parsing_and_caps():
    mixed = {
        'recommItems': [
            friend_request('u2', 'B', '', 20),
            friend_request('u9', 'Gợi ý', '', 5, kind=1),
            friend_request('u1', 'A', 'hi', 10),
        ]
    }
    parsed = fi.received_requests(mixed)
    assert_that(
        'keeps only received requests (type 2), oldest first, drops Zalo suggestions (type 1)',
        [item['uid'] for item in parsed] == ['u1', 'u2'] and parsed[0]['message'] == 'hi',
        parsed,
    )
    huge = fi.received_requests({'recommItems': [friend_request('u3', 'N' * 5000, 'x' * 20000, 1)]})
    assert_that(
        'untrusted note is cut to MAX_INTRO and the name to MAX_NAME',
        len(huge[0]['message']) == fi.MAX_INTRO == 500 and len(huge[0]['name']) == fi.MAX_NAME,
        (len(huge[0]['message']), len(huge[0]['name'])),
    )
    uncapped = {'uid': 'u3', 'name': 'N' * 5000, 'message': 'x' * 20000, 'time': 1}
    event = fi.intro_event(dict(CONNECTION), uncapped)
    assert_that(
        'the Inbox event is capped as well, even from an uncapped request',
        event['text'].count('x') == fi.MAX_INTRO
        and len(event['sender_name']) == fi.MAX_NAME
        and len(event['metadata']['intro']) == fi.MAX_INTRO,
    )


def texts_in_language(lang):
    token = localefmt._UI_YEU_CAU.set(lang)
    try:
        return fi.intro_text('Chị là Lan'), fi.intro_text('')
    finally:
        localefmt._UI_YEU_CAU.reset(token)


def inbox_language():
    vi_with_note, vi_without = texts_in_language('vi')
    en_with_note, en_without = texts_in_language('en')
    assert_that(
        'Vietnamese interface gives Vietnamese Inbox text',
        'Lời nhắn kèm lời mời' in vi_with_note and 'không kèm lời nhắn' in vi_without,
        (vi_with_note, vi_without),
    )
    assert_that(
        "English interface gives English Inbox text and leaves the person's words untouched",
        en_with_note.startswith('[Message sent with the friend request')
        and en_with_note.endswith('Chị là Lan')
        and 'sent no introduction' in en_without,
        (en_with_note, en_without),
    )


def eligibility():
    cfg = {'nhan_ket_ban': True}
    bot = started_transport(cfg)
    noon = datetime.datetime(2026, 10, 15, 12, 0)

    def reason(at=noon):
        return fi.why_not(ACCOUNT, at)

    assert_that('on, no hour limit, default audience: allowed', reason() == '')
    cfg['audience'] = 'chon'
    assert_that('audience limited to chosen people: skipped', reason() == 'chosen_only')
    cfg['audience'] = 'garbage'
    assert_that(
        "an unknown audience value is read as the narrowest one ('chon'): skipped",
        reason() == 'chosen_only',
    )
    cfg['audience'] = 'all'
    # Review: a bot allowed real outside actions must not be handed to strangers it just befriended.
    for level in ('auto', 'full'):
        cfg['muc_quyen'] = level
        assert_that(
            f"bot at '{level}': skipped (a stranger could trigger real actions)",
            reason() == 'high_level',
        )
    cfg['muc_quyen'] = 'read_docs'
    assert_that("bot at 'read_docs': allowed", reason() == '')
    del cfg['muc_quyen']

    cfg['gio_truc'] = {'tu': '08:00', 'den': '11:00'}
    assert_that('outside the active hours: skipped', reason() == 'off_hours')
    assert_that(
        'within the active hours: allowed',
        reason(datetime.datetime(2026, 10, 15, 9, 0)) == '',
    )
    del cfg['gio_truc']
    cfg['nhan_ket_ban'] = False
    assert_that('switched off: skipped', reason() == 'off')
    bot.stop()
    assert_that('no bot on duty: skipped', reason() == 'no_bot')

    def failing_cfg():
        raise RuntimeError('config store broken')

    broken_bot = zp.Transport(ACCOUNT, [], record_turn, cfg_fn=failing_cfg)
    broken_bot.start()
    assert_that(
        'a bot config that throws never leaks into the read loop',
        fi.why_not(ACCOUNT) == 'no_bot',
    )
    broken_bot.stop()


async def intake_off():
    reset_round_state()
    bot = started_transport({'nhan_ket_ban': False})
    fake_zalo['requests'] = [
        friend_request('p1', 'Hương Lan', 'Chị là Lan, mẹ bạn Minh An lớp 2A', 100)
    ]
    assert_that(
        'intake off: no round, no CLI call',
        not await one_round() and not cli_calls,
        cli_calls,
    )
    bot.stop()


async def blocked_by_hours_or_audience():
    cfg = {'nhan_ket_ban': True, 'gio_truc': hour_window_two_hours_ahead()}
    bot = started_transport(cfg)
    reset_round_state()
    assert_that(
        'outside the hours: no round, no CLI call, request still pending',
        not await one_round() and not cli_calls and len(fake_zalo['requests']) == 1,
        cli_calls,
    )
    del cfg['gio_truc']
    cfg['audience'] = 'chon'
    assert_that(
        "audience 'chon': no round, no CLI call, request still pending",
        not await one_round() and not cli_calls and len(fake_zalo['requests']) == 1,
        cli_calls,
    )
    bot.stop()


async def accept_and_record():
    """Intake on: accept both, store each note, hand each to the bot. Returns the running bot."""
    reset_round_state()
    bot = started_transport({'nhan_ket_ban': True})
    fake_zalo['requests'] = [
        friend_request('p1', 'Hương Lan', 'Chị là Lan, mẹ bạn Minh An lớp 2A', 100),
        friend_request('p2', 'Mai Hoa', '', 200),
    ]
    round_started_at = time.time()
    await one_round()
    assert_that(
        'both requests accepted, inside the right connection session',
        accepted_uids() == ['p1', 'p2'] and all(call[2] == SESSION_HOME for call in cli_calls),
        cli_calls,
    )
    assert_that(
        "each CLI call uses the short timeout, not run_cli's default of 120 s",
        cli_calls and all(call[3] == fi.CLI_TIMEOUT <= 20 for call in cli_calls),
        [call[3] for call in cli_calls],
    )
    with_note = inbox_texts('p1')
    assert_that(
        "CANARY: the note lands in the Inbox as that person's first message",
        with_note
        and any('Chị là Lan, mẹ bạn Minh An lớp 2A' in (text or '') for text in with_note),
        with_note,
    )
    without_note = inbox_texts('p2')
    assert_that(
        'no note: the Inbox says so (so the bot will ask)',
        without_note and any('không kèm lời nhắn' in (text or '') for text in without_note),
        without_note,
    )
    await flush_gathered()
    turn_texts = [turn[0] for turn in bot_turns]
    assert_that(
        'CANARY: the bot gets the note (and therefore does not ask again)',
        any('mẹ bạn Minh An lớp 2A' in text for text in turn_texts),
        turn_texts,
    )
    assert_that(
        'it also gets the empty one (and therefore asks for what is missing)',
        any('không kèm lời nhắn' in text for text in turn_texts),
        turn_texts,
    )
    assert_that('one turn per person', len(bot_turns) == 2, bot_turns)
    return bot, round_started_at


async def polling_cadence(round_started_at):
    wait = fi._poll[ACCOUNT]['next'] - round_started_at
    assert_that(
        'after a round the next check is POLL_SECONDS (one hour) later',
        fi.POLL_SECONDS == 3600 and fi.POLL_SECONDS - 1 <= wait <= fi.POLL_SECONDS + 5,
        wait,
    )
    calls_so_far = len(cli_calls)
    assert_that(
        'not due yet: start_round does nothing and calls nothing',
        not await one_round() and len(cli_calls) == calls_so_far,
    )
    gaps = []
    for _ in range(4):
        make_due()
        await one_round()
        gaps.append(fi._poll[ACCOUNT]['gap'])
    assert_that('nothing waiting: still one check per hour', gaps == [3600] * 4, gaps)
    assert_that(
        'which caps it at 86400 / POLL_SECONDS = 24 checks a day', 86400 // fi.POLL_SECONDS == 24
    )

    fake_zalo['requests'] = [friend_request('p9', 'Mới', '', 900)]
    make_due()
    await one_round()
    assert_that(
        'a fresh request does not speed up polling',
        fi._poll[ACCOUNT]['gap'] == fi.POLL_SECONDS,
    )

    bot_turns.clear()
    replay = fi.intro_event(
        dict(CONNECTION), {'uid': 'p1', 'name': 'Hương Lan', 'message': 'x', 'time': 100}
    )
    outcome = conversations.ghi_su_kien(replay)
    assert_that(
        'writing the same request again is caught as a duplicate (stable message id)',
        outcome.get('trung') is True,
        outcome,
    )


def backoff_seconds_left(uid):
    record = fi._fails.get((ACCOUNT, uid)) or {}
    return record, record.get('until', 0) - time.time()


async def refused_accepts():
    reset_round_state()
    fake_zalo['requests'] = [
        friend_request('r1', 'Bị chặn', 'Mẹ bạn Hà lớp 2K11', 300),
        friend_request('r2', 'B', '', 310),
        friend_request('r3', 'C', '', 320),
    ]
    fake_zalo['accept_fail'] = {'r1'}
    await one_round()
    assert_that(
        'the first refusal ends the round: one accept call, newer requests not tried yet',
        accepted_uids() == ['r1'],
        accepted_uids(),
    )
    assert_that(
        'refused: nothing stored and nothing passed to the bot',
        inbox_texts('r1') is None and not bot_turns,
    )
    record, left = backoff_seconds_left('r1')
    assert_that(
        'the refused person is put on hold for FAIL_BACKOFF',
        record.get('n') == 1 and fi.FAIL_BACKOFF - 5 <= left <= fi.FAIL_BACKOFF,
        record,
    )

    cli_calls.clear()
    make_due()
    await one_round()
    assert_that(
        'the next round passes over the held person and reaches the newer ones',
        accepted_uids() == ['r2', 'r3'],
        accepted_uids(),
    )
    assert_that(
        'and those are stored',
        inbox_texts('r2') is not None and inbox_texts('r3') is not None,
    )
    cli_calls.clear()
    make_due()
    await one_round()
    assert_that(
        'while still on hold the refused person gets no accept call at all',
        accepted_uids() == [],
        accepted_uids(),
    )

    # Jump past each hold ("much later") and keep failing up to MAX_FAILS; after that the person is dropped.
    much_later = time.time() + 10**6
    for attempt in range(fi.MAX_FAILS + 2):
        make_due()
        await fi.run_once(dict(CONNECTION), now=much_later + attempt * 10**6)
        if attempt == 0:
            record, left = backoff_seconds_left('r1')
            assert_that(
                'a second refusal doubles the hold',
                record.get('n') == 2 and 2 * fi.FAIL_BACKOFF - 5 <= left <= 2 * fi.FAIL_BACKOFF,
                record,
            )
    assert_that(
        'after MAX_FAILS refusals the person is never tried again (no endless failing calls)',
        accepted_uids().count('r1') == fi.MAX_FAILS - 1
        and fi.skipped(ACCOUNT, 'r1', much_later * 10),
        accepted_uids(),
    )
    assert_that(
        'people on hold do not make the account poll faster',
        fi._poll[ACCOUNT]['gap'] == fi.POLL_SECONDS,
        fi._poll[ACCOUNT],
    )

    fake_zalo['accept_fail'] = set()
    fi._fails.clear()
    cli_calls.clear()
    make_due()
    await one_round()
    assert_that(
        'once Zalo accepts again (after a restart) the person gets through',
        accepted_uids() == ['r1'] and inbox_texts('r1'),
    )


async def burst_is_spread():
    reset_round_state()
    total = fi.MAX_PER_ROUND + 3
    fake_zalo['requests'] = [friend_request(f'q{i}', f'N{i}', '', 400 + i) for i in range(total)]
    summary = await fi.run_once(dict(CONNECTION))
    assert_that(
        'no more than MAX_PER_ROUND accepted per round, the rest wait their turn',
        summary['accepted'] == fi.MAX_PER_ROUND and summary['pending'] == total,
        summary,
    )


async def switched_off_mid_round(previous_bot):
    reset_round_state()
    previous_bot.stop()
    cfg = {'nhan_ket_ban': True}
    bot = started_transport(cfg)
    fake_zalo['requests'] = [friend_request('s1', 'A', '', 1), friend_request('s2', 'B', '', 2)]

    async def turn_off_after_accept(conn, command, positionals=None, options=None, timeout=120):
        result = await fake_run_cli(conn, command, positionals, options, timeout)
        if command == ACCEPT:
            cfg['nhan_ket_ban'] = False
        return result

    zalo_cli.run_cli = turn_off_after_accept
    await fi.run_once(dict(CONNECTION))
    zalo_cli.run_cli = fake_run_cli
    assert_that(
        'the owner turning it off mid-round stops any further accepts',
        accepted_uids() == ['s1'],
        accepted_uids(),
    )
    cfg['nhan_ket_ban'] = True
    return bot


async def unreadable_or_old_cli():
    reset_round_state()

    async def not_logged_in(conn, command, positionals=None, options=None, timeout=120):
        return False, None, 'Not logged in'

    zalo_cli.run_cli = not_logged_in
    summary = await fi.run_once(dict(CONNECTION))
    assert_that(
        'Zalo unreadable: error returned, nothing raised, next try pushed back',
        summary.get('error') == 'Not logged in'
        and fi._poll[ACCOUNT]['next'] - time.time() >= fi.POLL_SECONDS - 5,
        summary,
    )

    async def cli_without_command(conn, command, positionals=None, options=None, timeout=120):
        return False, None, "CLI Zalo thoát mã 1. error: unknown command 'recommendations'"

    zalo_cli.run_cli = cli_without_command
    asked_at = time.time()
    summary = await fi.run_once(dict(CONNECTION))
    assert_that(
        'a CLI lacking the command pauses intake for UNSUPPORTED_WAIT instead of failing each round',
        summary.get('unsupported')
        and fi._poll[ACCOUNT]['next'] - asked_at >= fi.UNSUPPORTED_WAIT - 5,
        summary,
    )
    zalo_cli.run_cli = fake_run_cli


async def read_loop_never_waits(current_bot):
    # The CLI hangs longer than this whole window. The real read loop must keep reading anyway
    # (awaiting the round inline, the pre-review way, yields a single read and then silence).
    reset_round_state()
    fi.CLI_TIMEOUT = 3.0
    fake_zalo['stall'] = 5.0
    fake_zalo['requests'] = [friend_request('t1', 'A', '', 1)]
    reads = await run_read_loop(0.8)
    assert_that(
        'hung CLI: the read loop did start a round',
        any(call[0] == RECOMMENDATIONS for call in cli_calls),
        cli_calls,
    )
    assert_that(
        'hung CLI: reading went on while the call hung (beat 0.1 s over 0.8 s)',
        reads >= 4,
        reads,
    )
    assert_that(
        'hung CLI: the call carries CLI_TIMEOUT', cli_calls and cli_calls[0][3] == fi.CLI_TIMEOUT
    )
    assert_that(
        'one round per account at a time, even while it hangs',
        len(recommendation_calls()) == 1,
        cli_calls,
    )
    await asyncio.sleep(0.05)
    assert_that(
        'stopping the read loop cancels the hung round',
        not fi._tasks and not fake_zalo['stall_done'],
        (fi._tasks, fake_zalo),
    )

    # A CLI that ignores its own timeout: the per-round cap still ends it.
    reset_round_state()
    fi.CLI_TIMEOUT = 30
    saved_round_cap = fi.ROUND_TIMEOUT
    fi.ROUND_TIMEOUT = 0.4
    fake_zalo['stall'] = 5.0
    fi.start_round(dict(CONNECTION))
    round_task = fi._tasks.get(ACCOUNT)
    began = time.time()
    await asyncio.wait_for(asyncio.shield(round_task), 3)
    assert_that(
        'a round hanging past ROUND_TIMEOUT is stopped (logged, never raised)',
        round_task.done() and not round_task.cancelled() and time.time() - began < 1.5,
    )
    assert_that('and no new round is retried straight away', not fi.due(ACCOUNT))
    fi.ROUND_TIMEOUT = saved_round_cap
    fi.CLI_TIMEOUT = 20

    # A second start while one round is still running is a no-op.
    reset_round_state()
    fake_zalo['stall'] = 0.3
    first_start = fi.start_round(dict(CONNECTION))
    make_due()  # due again, yet the first round has not finished
    second_start = fi.start_round(dict(CONNECTION))
    await fi._tasks[ACCOUNT]
    assert_that('only one task per account at a time', first_start and not second_start)

    # An exception inside the intake round: it is logged and reading continues.
    reset_round_state()
    fake_zalo['raise'] = True
    reads = await run_read_loop(0.8)
    assert_that(
        'an exception in a round: the read loop keeps reading',
        reads >= 4 and cli_calls,
        (reads, cli_calls),
    )
    fake_zalo['raise'] = False

    reset_round_state()
    saved_start_round = fi.start_round

    def start_round_bug(conn, now=None):
        raise RuntimeError('bug in start_round')

    fi.start_round = start_round_bug
    reads = await run_read_loop(0.8)
    fi.start_round = saved_start_round
    assert_that('an exception while starting a round: reading continues', reads >= 4, reads)

    # Outside the hours, via the real read loop: reads go on and Zalo is never asked about friends.
    reset_round_state()
    current_bot.stop()
    bot = started_transport({'nhan_ket_ban': True, 'gio_truc': hour_window_two_hours_ahead()})
    reads = await run_read_loop(0.6)
    assert_that(
        'outside the hours via the read loop: reading continues, no friend call',
        reads >= 3 and not cli_calls,
        (reads, cli_calls),
    )
    bot.stop()


def dashboard_and_sources():
    form_js = (ROOT / 'dashboard' / 'chatbots.js').read_text(encoding='utf-8')
    assert_that(
        'the bot form has the switch and sends nhan_ket_ban',
        "tickRow('cbNhanKetBan', bot && bot.nhan_ket_ban" in form_js and 'nhan_ket_ban:' in form_js,
    )
    assert_that(
        'the switch lives in a box that starts hidden',
        '<div id="cbKbBox" style="display:none">' in form_js,
    )
    assert_that(
        'it shows only while a personal Zalo account is ticked',
        "account.channel === 'zalo_personal'" in form_js
        and 'const personalZalo = form.hasPersonalZalo();' in form_js
        and "querySelector('#cbKbBox').style.display = personalZalo ? '' : 'none'" in form_js,
    )
    assert_that(
        'it is never sent as on for a bot with no personal Zalo account',
        "nhan_ket_ban: flag(personalZalo && tickOf('#cbNhanKetBan'))" in form_js,
    )
    main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
    assert_that('POST /chatbots accepts nhan_ket_ban', 'nhan_ket_ban: str = Form("")' in main_src)
    channel_src = (SERVER / 'zalo_personal_channel.py').read_text(encoding='utf-8')
    assert_that(
        'the read loop does not await the intake',
        'await _nhan_loi_moi' not in channel_src and '_nhan_loi_moi(conn)' in channel_src,
    )
    watched = (SERVER / 'zalo_friend_intake.py', ROOT / 'tests' / 'python' / 'test_zalo_ket_ban.py')
    assert_that(
        'no long dash in the intake module or this test',
        all(chr(0x2014) not in path.read_text(encoding='utf-8') for path in watched),
    )


async def main_flow():
    setting_switch()
    parsing_and_caps()
    inbox_language()
    eligibility()
    await intake_off()
    await blocked_by_hours_or_audience()
    bot, round_started_at = await accept_and_record()
    await polling_cadence(round_started_at)
    await refused_accepts()
    await burst_is_spread()
    bot = await switched_off_mid_round(bot)
    await unreadable_or_old_cli()
    await read_loop_never_waits(bot)
    dashboard_and_sources()


asyncio.run(main_flow())
print()
if problems:
    print(f'{len(problems)} FAIL')
    sys.exit(1)
print('Tất cả xanh.')
