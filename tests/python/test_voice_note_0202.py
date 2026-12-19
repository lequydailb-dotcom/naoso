"""Spoken notes: the voice-note tool, plus reminders that send their text as audio.

Run:
    python tests/run.py voice_note
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-voice-')

import reminders  # noqa: E402
import voice_note  # noqa: E402

fails = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        fails.append(name)


BRAIN = Path(tempfile.mkdtemp(prefix='naota-voice-brain-'))
FAKE_MP3 = b'ID3fakeaudio'
VOICE_LINK = 'attachments/voice/v1.mp3'
spoken = []


async def record_synth(text, voice):
    spoken.append((text, voice))
    return FAKE_MP3


async def make_note(text, brain=None):
    target = str(BRAIN) if brain is None else brain
    return await voice_note.make(target, text, synth=record_synth)


async def check_voice_note_tool():
    result = await make_note('**Doanh thu** hôm nay [xem](https://x.y) 12 triệu')
    saved_ok = (
        result['ok']
        and result['rel_path'].startswith('attachments/voice/')
        and (BRAIN / result['rel_path']).read_bytes() == FAKE_MP3
    )
    check('the audio lands in attachments/voice of the brain', saved_ok)
    last_text, last_voice = spoken[-1]
    check(
        'markdown marks and URLs are not spoken, link text is',
        '**' not in last_text and 'https' not in last_text and 'xem' in last_text,
    )
    check('Vietnamese input is spoken with the Vietnamese voice', last_voice == voice_note.VI_VOICE)
    check(
        'an explicit voice name is kept',
        voice_note.pick_voice('hello', 'en-GB-SoniaNeural') == 'en-GB-SoniaNeural',
    )
    check(
        'a voice name that looks like a path is dropped',
        voice_note.pick_voice('hello', '../../etc') != '../../etc',
    )
    check('text past the length cap is refused', not (await make_note('a ' * 800))['ok'])
    check('whitespace-only text is refused', not (await make_note('   '))['ok'])
    check('a missing brain path is refused', not (await make_note('xin chào', brain=''))['ok'])


def write_file(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def build_reminders(messages, audio_files):
    async def send_telegram(chat_id, text, **kwargs):
        messages.append((chat_id, text, kwargs))
        return True, ''

    async def make_voice(brain, text):
        return VOICE_LINK

    async def send_file(chat_id, path, brain):
        audio_files.append((chat_id, path))
        return True, ''

    deps = reminders.RemindersDeps(
        brain_root=lambda _b: str(BRAIN),
        atomic_write_text=write_file,
        send_telegram=send_telegram,
        build_system_prompt=lambda _b: '',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [str(BRAIN)],
        make_voice=make_voice,
        send_file=send_file,
    )
    return reminders.RemindersFeature(deps)


def new_reminder(feature, text, **extra):
    return feature._create(
        str(BRAIN), text, delay_min=1, mode='notify', allow_no_channel=True, **extra
    )


async def check_spoken_reminders():
    messages = []
    audio_files = []
    feature = build_reminders(messages, audio_files)

    spoken_one = new_reminder(feature, 'uống thuốc', speak=True)
    check(
        'the speak flag is saved and shown',
        spoken_one['speak'] is True and feature._view(spoken_one)['speak'] is True,
    )
    await feature._fire(str(BRAIN), dict(spoken_one, chat_id='123'))
    check(
        'the reminder text links to the voice note',
        messages and '[🔊 Tin thoại](attachments/voice/v1.mp3)' in messages[-1][1],
    )
    check(
        'the mp3 itself goes to the chat',
        audio_files == [('123', str(BRAIN / VOICE_LINK))],
    )

    silent = new_reminder(feature, 'không đọc')
    files_before = len(audio_files)
    await feature._fire(str(BRAIN), dict(silent, chat_id='123'))
    check(
        'a reminder without speak sends no audio',
        len(audio_files) == files_before and 'Tin thoại' not in messages[-1][1],
    )

    toggled = new_reminder(feature, 'x', speak=True)
    updated = feature.update(str(BRAIN), toggled['id'], speak='false')
    check(
        'update can switch speak off',
        updated['ok'] and updated['reminder']['speak'] is False,
    )


async def run_async_checks():
    await check_voice_note_tool()
    await check_spoken_reminders()


def read_repo(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


asyncio.run(run_async_checks())

manifest = read_repo('system', 'plugins', 'voice-note', 'plugin.yaml')
check(
    'the plugin manifest names the tool and asks only for safe mode',
    'naota_voice_note' in manifest and 'min_mode: safe' in manifest,
)
renderer = read_repo('dashboard', 'chat-render.js')
check(
    'the chat view turns audio links into a player',
    'AUDIO_TYPES.test(' in renderer and '<audio class="nt-audio" controls' in renderer,
)
telegram = read_repo('server', 'telegram_bot.py')
check('the Telegram bot uploads mp3 through sendAudio', 'sendAudio' in telegram)

print()
print('FAIL' if fails else 'PASS', f'({len(fails)} failed)')
raise SystemExit(1 if fails else 0)
