"""A chat answer kept out of the bell can still send a push to the phone.

    python tests/python/test_chat_answer_push_hidden.py

Background: notices whose content already sits in a chat with its own red dot stopped going to the
bell. That change also dropped the push, so long answers, follow-ups from background jobs and Gate
tasks never reached a phone left in a pocket, where no red dot can be seen. With "notify every
answer" on, short answers still buzzed and long ones did not.

What must hold:
- a chat turn's answer (push_if_away) is pushed whenever the notice would have rung, or when
  "notify every answer" is on;
- it still puts nothing in the bell, it names its chat (so a device already showing that chat
  stays quiet), and tapping it opens that chat;
- with the defaults (switch off, only urgent notices ring) nothing is pushed, as before;
- a job result posted into a chat (without push_if_away) and a muted partner keep the old
  behaviour and push nothing.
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

failed = []
captured = []
LONG_TURN_SECONDS = 400


def check(name, cond, extra='') -> None:
    suffix = ''
    if extra and not cond:
        suffix = '  [' + str(extra)[:300] + ']'
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failed.append(name)


async def capture_push(*args, **kwargs):
    captured.append((args, kwargs))
    sent, gone, errors = 1, 0, []
    return sent, gone, errors


# Pushes land in `captured` instead of going out; one device counts as subscribed; Gate is idle.
main.webpush.gui_het = capture_push
webpush.so_sub = lambda: 1
main.cfgmod.gate_active = lambda: False
sessions = main.get_store()
FOLLOWUP_HEAD = main.turn_done_notice.FOLLOWUP_HEAD


def set_push(**changes) -> None:
    """Change keys of the `push` settings section; passing None deletes the key."""
    settings = main.cfgmod.read_settings()
    section = dict(settings.get('push') or {})
    section.update({key: value for key, value in changes.items() if value is not None})
    for key in [key for key, value in changes.items() if value is None]:
        section.pop(key, None)
    settings['push'] = section
    main.cfgmod.write_settings(settings)


def open_session(title, channel):
    row = sessions.create_session(title, channel=channel)
    if isinstance(row, dict):
        return row['id']
    return row


async def let_tasks_run():
    await asyncio.sleep(0.05)


def bell_size():
    return len(inbox.danh_sach(50))


async def scenario() -> None:
    chat_id = open_session('Chat', 'web')
    sessions.rename(chat_id, 'Video render')

    async def end_turn(tag, question, answer, seconds, reset_limit=True):
        # The push limiter allows one push per chat every 10 minutes, so most cases reset it.
        if reset_limit:
            main.push_policy.reset()
        captured.clear()
        await main._bao_luot_dai_xong(chat_id, 'brain', tag, question, answer, seconds)
        await let_tasks_run()
        return list(captured)

    async def notice_into_chat(text, **kwargs):
        captured.clear()
        await main._notify_owner(main.WEB_CHAT_PREFIX + chat_id, text, **kwargs)
        await let_tasks_run()

    # Out of the box a long answer makes no sound.
    pushes = await end_turn('t1', 'render the video', 'The video is done.', LONG_TURN_SECONDS)
    check('default: a long answer does not push', pushes == [], pushes)

    # Turn on "notify every answer".
    set_push(turn_done='all')
    bell_before = bell_size()
    pushes = await end_turn(
        't2', 'render the video again', 'The second video is done.', LONG_TURN_SECONDS
    )
    check('every answer: a long answer pushes once', len(pushes) == 1, pushes)
    args, kwargs = pushes[0] if pushes else ((), {})
    check(
        'the push names its chat and stays quiet where that chat is on screen',
        kwargs.get('quiet_if_visible') is True and kwargs.get('session_id') == chat_id,
        kwargs,
    )
    check('a tap opens the chat', len(args) > 2 and args[2] == f'/?mo_phien={chat_id}', args)
    check('the push carries the answer', len(args) > 1 and 'second video' in args[1], args)
    check('nothing is added to the bell', bell_size() == bell_before)

    pushes = await end_turn(
        't2b', 'one more thing', 'Done too.', LONG_TURN_SECONDS, reset_limit=False
    )
    check('a second answer in the same chat within 10 minutes stays quiet', pushes == [], pushes)

    pushes = await end_turn('t3', FOLLOWUP_HEAD + ' ffmpeg', 'The audio is added.', 5)
    check("every answer: a background job's follow-up pushes", len(pushes) == 1, pushes)
    check(
        "the push is titled with the chat, not 'Naota'",
        pushes and pushes[0][0][0] == 'Video render',
        pushes,
    )
    pushes = await end_turn('t3', FOLLOWUP_HEAD + ' ffmpeg', 'The audio is added.', 5)
    check('the same turn does not push twice', pushes == [], pushes)

    notify_policy.set_mode('answer', 'off')
    pushes = await end_turn('t3b', 'render once more', 'Another video is done.', LONG_TURN_SECONDS)
    check('chat answers turned off in the filter: no push', pushes == [], pushes)
    notify_policy.set_mode('answer', 'all')

    set_push(preview='hidden')
    pushes = await end_turn('t4', 'render a third', 'A secret result.', LONG_TURN_SECONDS)
    check(
        'hidden preview: the push does not carry the text',
        len(pushes) == 1 and 'secret' not in pushes[0][0][1],
        pushes,
    )
    set_push(preview=None, turn_done=None)

    # Back to the switch being off, except that job results may ring: long answers push again.
    for group in notify_policy.GROUPS:
        notify_policy.set_mode(group, 'important')
    pushes = await end_turn('t5', 'render a fourth', 'The fourth video is done.', LONG_TURN_SECONDS)
    check('job results ring: a long answer pushes', len(pushes) == 1, pushes)

    await notice_into_chat("Job 'Price list' is done.")
    check('a job result reported into a chat still does not push', captured == [], captured)
    await notice_into_chat("Job 'Budget ramp' is blocked.", level='urgent')
    check('an urgent notice still pushes', len(captured) == 1, captured)

    partner_chat = open_session('Partner', 'agent:writer')
    original_muted = main._partner_muted
    main._partner_muted = lambda _row: True
    try:
        captured.clear()
        await main._bo_vao_hom_thu(
            main.WEB_CHAT_PREFIX + partner_chat,
            'The draft is done.',
            kind='answer',
            source='job',
            push_if_away=True,
        )
        await let_tasks_run()
        check("a muted partner's answer does not push", captured == [], captured)
    finally:
        main._partner_muted = original_muted


asyncio.run(scenario())

NAME = 'test_chat_answer_push_hidden'
if failed:
    print(f'\nFAIL - {NAME}: {len(failed)}: ' + ', '.join(failed))
    raise SystemExit(1)
print(f'\nOK - {NAME}: all pass')
