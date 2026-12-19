"""When a scheduled `task` reminder runs, the pictures that run produced are sent
to the chat that asked for it (#1285).

A report rendered as an image (an ads summary on a fixed template) arrived in the
owner's Zalo bot as text alone. Chat replies already pushed images through
`sendPhoto`, but the reminder path only ever sent text, so the picture never left
the brain.

What has to hold:
  1. images that the answer names AND that were written during this run go to the reminder's chat;
  2. an older picture, a non-image file, an image that is too big, and anything beyond RUN_IMAGES_MAX stay home;
  3. a `notify` reminder and a failed run send no picture;
  4. an image that fails to send never fails the reminder (the text is already out);
  5. `zalo:<id>` is routed through the Zalo bot's own allow-list (main._zalo_send_file_to).

    python tests/run.py reminder_run_images      (no network)"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-rem-img-')

import reminders  # noqa: E402

failed_labels = []


def expect(label, passed, note=None):
    detail = '' if passed or note is None else f'  [{note}]'
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        failed_labels.append(label)


brain_dir = Path(tempfile.mkdtemp(prefix='naota-rem-img-brain-'))
attachments = brain_dir / 'attachments'
attachments.mkdir()

# A picture from an hour ago: named in the answer, but not made by this run.
stale_picture = attachments / 'old.png'
stale_picture.write_bytes(b'\x89PNG old')
an_hour_ago = time.time() - 3600
os.utime(stale_picture, (an_hour_ago, an_hour_ago))

# What a run writes into attachments/, and how big each file is.
RUN_OUTPUT = ('report.png', 'chart.jpg', 'big.png', 'notes.pdf', 'a.png', 'b.png', 'c.png')


def size_of(name):
    return reminders.RUN_IMAGE_MAX_BYTES + 1 if name == 'big.png' else 64


def write_text_file(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def image_links(*names):
    return ' '.join(f'![x](attachments/{name})' for name in names)


async def check_reminder_images():
    texts_sent = []  # (chat_id, text)
    files_sent = []  # (chat_id, file name)
    engine_reply = {'text': '', 'err': ''}
    file_send_outcome = {'value': (True, '')}

    async def send_text(chat_id, text, **kwargs):
        texts_sent.append((chat_id, text))
        return True, ''

    async def send_file(chat_id, path, brain):
        files_sent.append((chat_id, Path(path).name))
        outcome = file_send_outcome['value']
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    feature = reminders.RemindersFeature(
        reminders.RemindersDeps(
            brain_root=lambda _brain: str(brain_dir),
            atomic_write_text=write_text_file,
            send_telegram=send_text,
            build_system_prompt=lambda _brain: '',
            aux_model=lambda: None,
            safe_tools=[],
            readonly_tools=[],
            scheduler_brains=lambda: [str(brain_dir)],
            send_file=send_file,
        )
    )

    async def fake_run(brain, text, muc_quyen='', **kwargs):
        # Like a real engine, the run writes its pictures while the turn is in progress.
        for name in RUN_OUTPUT:
            (attachments / name).write_bytes(b'x' * size_of(name))
        return engine_reply['text'], engine_reply['err']

    feature._run_task = fake_run
    reminder = feature._create(
        str(brain_dir), 'báo cáo ads', delay_min=1, mode='task', allow_no_channel=True
    )

    async def fire_into(chat_id, which=reminder):
        await feature._fire(str(brain_dir), dict(which, chat_id=chat_id))

    # One run that names two fresh pictures plus three files that must stay home.
    engine_reply['text'] = (
        'Báo cáo hôm nay:\n\n![report](attachments/report.png)\n\n![chart](attachments/chart.jpg)\n\n'
        '![cũ](attachments/old.png) [ghi chú](attachments/notes.pdf) ![to](attachments/big.png)'
    )
    await fire_into('zalo:777')
    expect(
        'the text went out first',
        texts_sent and texts_sent[-1][0] == 'zalo:777' and 'Báo cáo hôm nay' in texts_sent[-1][1],
        texts_sent,
    )
    expect(
        'the two pictures of this run are sent to the same chat',
        sorted(files_sent) == [('zalo:777', 'chart.jpg'), ('zalo:777', 'report.png')],
        files_sent,
    )
    expect(
        'an old picture, a PDF and an oversized image are not sent',
        not any(name in ('old.png', 'notes.pdf', 'big.png') for _chat, name in files_sent),
        files_sent,
    )

    files_sent.clear()
    engine_reply['text'] = image_links('report.png', 'chart.jpg', 'a.png', 'b.png', 'c.png')
    await fire_into('123')
    expect(
        'at most RUN_IMAGES_MAX pictures per run',
        len(files_sent) == reminders.RUN_IMAGES_MAX,
        files_sent,
    )

    files_sent.clear()
    engine_reply['text'], engine_reply['err'] = '', 'engine down'
    await fire_into('123')
    expect('a failed run sends no picture', files_sent == [], files_sent)

    engine_reply['text'], engine_reply['err'] = '![report](attachments/report.png)', ''
    for failure in ((False, 'sendPhoto HTTP 400'), RuntimeError('network')):
        files_sent.clear()
        texts_before = len(texts_sent)
        file_send_outcome['value'] = failure
        await fire_into('zalo:777')
        expect(
            f'a failed image ({type(failure).__name__}) does not fail the reminder',
            len(texts_sent) == texts_before + 1 and len(files_sent) == 1,
        )
    file_send_outcome['value'] = (True, '')

    files_sent.clear()
    plain_notice = feature._create(
        str(brain_dir),
        '![report](attachments/report.png)',
        delay_min=1,
        mode='notify',
        allow_no_channel=True,
    )
    (attachments / 'report.png').write_bytes(b'fresh')
    await fire_into('123', plain_notice)
    expect('a plain `notify` reminder sends no picture', files_sent == [], files_sent)


asyncio.run(check_reminder_images())

main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
file_sender_src = main_src[
    main_src.index('async def _send_voice_file(') : main_src.index(
        'import my_tasks as my_tasks_mod'
    )
]
expect(
    'a zalo: chat goes to the Zalo bot, not to Telegram',
    'if target.startswith("zalo:"):' in file_sender_src
    and '_zalo_send_file_to(target[len("zalo:"):], path)' in file_sender_src,
)
expect(
    "the Zalo path keeps the bot's allow-list",
    'if not target or (allowed and target not in allowed):' in file_sender_src
    and 'if not zcfg.get("enabled") or not zcfg.get("token"):' in file_sender_src,
)
expect(
    'the web chat still gets no file (it shows the embedded image)',
    'target.startswith("web:")' in file_sender_src,
)

print()
print('FAIL' if failed_labels else 'PASS', f'({len(failed_labels)} failed)')
raise SystemExit(1 if failed_labels else 0)
