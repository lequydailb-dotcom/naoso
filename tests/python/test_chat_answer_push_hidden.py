"""A chat answer that stays out of the bell must still be able to buzz the phone.

    python tests/python/test_chat_answer_push_hidden.py

An earlier change stopped putting a notice in the bell when its content already lives in a
chat that shows its own red dot. The push was dropped along with it, so long answers,
background job follow-ups and Gate tasks no longer reached a phone in a pocket, where no red
dot is visible. With "notify every answer" enabled, short answers buzzed but long ones did not.

Expected behaviour:
- the answer of a chat turn (push_if_away) is pushed when the notice would have rung, or
  when "notify every answer" is enabled;
- it still adds nothing to the bell, names its chat (so the device showing that chat stays
  silent) and opens that chat when tapped;
- the default (only urgent notices ring, switch off) is unchanged: no push;
- a job result posted into a chat (no push_if_away) and a muted partner keep the earlier
  behaviour: no push.
"""

import _paths  # noqa: F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-chat-answer-push-')

import inbox  # noqa: E402
import main  # noqa: E402
import notify_policy  # noqa: E402
import webpush  # noqa: E402

fails = []
sent_pushes = []
LONG_TURN_SECONDS = 400


def check(name, cond, extra='') -> None:
    detail = ('  [' + str(extra)[:300] + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        fails.append(name)


async def record_push(*args, **kwargs):
    sent_pushes.append((args, kwargs))
    return 1, 0, []


# Every push is captured instead of sent, one device is "subscribed", and Gate is idle.
main.webpush.gui_het = record_push
webpush.so_sub = lambda: 1
main.cfgmod.gate_active = lambda: False
store = main.get_store()
FOLLOWUP = main.turn_done_notice.FOLLOWUP_HEAD


def set_push(**changes) -> None:
    """Edit the push section of settings; a value of None removes that key."""
    settings = main.cfgmod.read_settings()
    push_settings = dict(settings.get('push') or {})
    for key, value in changes.items():
        if value is None:
            push_settings.pop(key, None)
        else:
            push_settings[key] = value
    settings['push'] = push_settings
    main.cfgmod.write_settings(settings)


def new_session_id(title, channel):
    created = store.create_session(title, channel=channel)
    return created['id'] if isinstance(created, dict) else created


async def settle():
    await asyncio.sleep(0.05)


async def run() -> None:
    chat_id = new_session_id('Chat', 'web')
    store.rename(chat_id, 'Video render')

    async def finish_turn(tag, question, answer, seconds, fresh=True):
        if fresh:
            # Pushes are rate limited to one per chat per 10 minutes; start each case clean.
            main.push_policy.reset()
        sent_pushes.clear()
        await main._bao_luot_dai_xong(chat_id, 'brain', tag, question, answer, seconds)
        await settle()
        return list(sent_pushes)

    async def notify_chat(text, **kwargs):
        sent_pushes.clear()
        await main._notify_owner(main.WEB_CHAT_PREFIX + chat_id, text, **kwargs)
        await settle()

    # Default settings: long answers stay silent.
    pushed = await finish_turn('t1', 'render the video', 'The video is done.', LONG_TURN_SECONDS)
    check('default: a long answer does not push', pushed == [], pushed)

    # "Notify every answer" on.
    set_push(turn_done='all')
    bell_count_before = len(inbox.danh_sach(50))
    pushed = await finish_turn(
        't2', 'render the video again', 'The second video is done.', LONG_TURN_SECONDS
    )
    check('every answer: a long answer pushes once', len(pushed) == 1, pushed)
    push_args, push_kwargs = pushed[0] if pushed else ((), {})
    check(
        'the push names its chat and stays quiet where that chat is on screen',
        push_kwargs.get('quiet_if_visible') is True and push_kwargs.get('session_id') == chat_id,
        push_kwargs,
    )
    check(
        'a tap opens the chat',
        len(push_args) > 2 and push_args[2] == f'/?mo_phien={chat_id}',
        push_args,
    )
    check(
        'the push carries the answer',
        len(push_args) > 1 and 'second video' in push_args[1],
        push_args,
    )
    check('nothing is added to the bell', len(inbox.danh_sach(50)) == bell_count_before)

    pushed = await finish_turn('t2b', 'one more thing', 'Done too.', LONG_TURN_SECONDS, fresh=False)
    check('a second answer in the same chat within 10 minutes stays quiet', pushed == [], pushed)

    pushed = await finish_turn('t3', FOLLOWUP + ' ffmpeg', 'The audio is added.', 5)
    check("every answer: a background job's follow-up pushes", len(pushed) == 1, pushed)
    check(
        "the push is titled with the chat, not 'Naota'",
        pushed and pushed[0][0][0] == 'Video render',
        pushed,
    )
    pushed = await finish_turn('t3', FOLLOWUP + ' ffmpeg', 'The audio is added.', 5)
    check('the same turn does not push twice', pushed == [], pushed)

    notify_policy.set_mode('answer', 'off')
    pushed = await finish_turn(
        't3b', 'render once more', 'Another video is done.', LONG_TURN_SECONDS
    )
    check('chat answers turned off in the filter: no push', pushed == [], pushed)
    notify_policy.set_mode('answer', 'all')

    set_push(preview='hidden')
    pushed = await finish_turn('t4', 'render a third', 'A secret result.', LONG_TURN_SECONDS)
    check(
        'hidden preview: the push does not carry the text',
        len(pushed) == 1 and 'secret' not in pushed[0][0][1],
        pushed,
    )
    set_push(preview=None, turn_done=None)

    # Switch off again, but the owner lets job results ring: long answers push as before.
    for group in notify_policy.GROUPS:
        notify_policy.set_mode(group, 'important')
    pushed = await finish_turn(
        't5', 'render a fourth', 'The fourth video is done.', LONG_TURN_SECONDS
    )
    check('job results ring: a long answer pushes', len(pushed) == 1, pushed)

    await notify_chat("Job 'Price list' is done.")
    check('a job result reported into a chat still does not push', sent_pushes == [], sent_pushes)
    await notify_chat("Job 'Budget ramp' is blocked.", level='urgent')
    check('an urgent notice still pushes', len(sent_pushes) == 1, sent_pushes)

    partner_id = new_session_id('Partner', 'agent:writer')
    real_muted_check = main._partner_muted
    main._partner_muted = lambda row: True
    try:
        sent_pushes.clear()
        await main._bo_vao_hom_thu(
            main.WEB_CHAT_PREFIX + partner_id,
            'The draft is done.',
            kind='answer',
            source='job',
            push_if_away=True,
        )
        await settle()
        check("a muted partner's answer does not push", sent_pushes == [], sent_pushes)
    finally:
        main._partner_muted = real_muted_check


asyncio.run(run())

if fails:
    print(f"\nFAIL - test_chat_answer_push_hidden: {len(fails)}: {', '.join(fails)}")
    raise SystemExit(1)
print('\nOK - test_chat_answer_push_hidden: all pass')
