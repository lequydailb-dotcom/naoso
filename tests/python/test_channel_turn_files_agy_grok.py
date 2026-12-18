"""A channel turn answered by Antigravity CLI or Grok Build delivers the files it created
(a voice note, an image).

    python tests/run.py channel_turn_files      (offline, fake engines)

In `main._tg_answer_engine` the Codex and Claude Code branches collect what a turn wrote or
embedded (`channel_context.collect_turn_files`), and Telegram and the other channels send
those after the reply. The Antigravity CLI and Grok Build branches returned `"files": []`,
so a voice note from `naota_voice_note` landed in the brain's attachments/voice/ and in the
stored reply, yet never reached the owner's Telegram. The voice note must also honour the
`voice.rate` saved in settings (voice_note._edge always spoke at "+0%").
"""

import _paths  # noqa: F401
import asyncio
import os
import sys
import tempfile
import types
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-turnfiles-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-turnfiles-brains-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import fast_path_runtime  # noqa: E402
import main  # noqa: E402
import voice_note  # noqa: E402

_fails = []

ENGINES = (('antigravity-cli', 'antigravity'), ('grok-cli', 'grok'))
DEDICATED_BOT = {
    'id': 'b1',
    'name': 'Shop',
    'brain': 'brain',
    'muc_quyen': 'full',
    'agent': {'brain': 'brain', 'slug': 'lan'},
}
# Saved voice.rate -> the rate Edge must be asked for. Anything malformed falls back.
RATE_CASES = (
    ('+50%', '+50%'),
    ('-20%', '-20%'),
    (None, '+0%'),
    ('fast', '+0%'),
    ('50%', '+0%'),
    ('+50% ; x', '+0%'),
    (150, '+0%'),
)


def check(name, cond, detail='') -> None:
    suffix = '' if cond else f'  [{str(detail)[:300]}]'
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        _fails.append(name)


class _LegacyPathOnly:
    def prepare(self, *a, **k):
        return fast_path_runtime.FastPathPlan('legacy', 'test', 'legacy')


main._FAST_PATH = _LegacyPathOnly()
main._apply_antigravity_hub = lambda *a, **k: None
main._apply_grok_hub = lambda *a, **k: None
main._plan_account_apply = lambda *a, **k: 'main'

BRAIN_ROOT = Path(main._brain_root('brain'))
ATTACHMENTS = BRAIN_ROOT / 'attachments'
ATTACHMENTS.mkdir(parents=True, exist_ok=True)
# An image from long ago that the answer merely mentions; it must not be resent.
OLD_IMAGE = ATTACHMENTS / 'old.png'
OLD_IMAGE.write_bytes(b'\x89PNG' + b'0' * 50)
os.utime(OLD_IMAGE, (1, 1))


class _FakeCli:
    """The turn's view of AntigravityCLI / GrokCLI: a tool writes a voice note and an
    image, and the answer embeds both."""

    def __init__(self, name) -> None:
        self.name = name
        self.session_id = 'thread-1'

    def is_available(self):
        return True

    async def query(self, prompt):
        voice_rel = f'attachments/voice/voice-{self.name}.mp3'
        chart_rel = f'attachments/chart-{self.name}.png'
        yield {
            'type': 'tool_call',
            'name': 'naota_voice_note',
            'id': '1',
            'input': {'text': 'xin chào'},
        }
        (ATTACHMENTS / 'voice').mkdir(parents=True, exist_ok=True)
        (BRAIN_ROOT / voice_rel).write_bytes(b'ID3' + b'0' * 200)
        (BRAIN_ROOT / chart_rel).write_bytes(b'\x89PNG' + b'0' * 50)
        yield {'type': 'tool_result', 'id': '1', 'content': f'saved at {voice_rel}'}
        answer = (
            f'Dạ đây ạ.\n\n[🔊 Tin thoại]({voice_rel})\n\nXin chào anh. '
            f'![biểu đồ]({chart_rel}) Xem thêm ![cũ](attachments/old.png)'
        )
        yield {'type': 'final', 'content': answer}


def answer_turn(provider, session_key, bot=None):
    session = {'last': None, 'sent': set(), 'or': None, session_key: _FakeCli(provider)}
    return asyncio.run(
        main._tg_answer_engine(
            'đọc cho anh nghe',
            {'chat_id': '1', 'chat_type': 'private'},
            None,
            chat_id='1',
            sess=session,
            brain='brain',
            mcfg={},
            prov=provider,
            kind='cli',
            api_key='',
            api_model='m',
            bot=bot,
        )
    )


def resolved(relative):
    return str((BRAIN_ROOT / relative).resolve())


for provider, session_key in ENGINES:
    reply = answer_turn(provider, session_key)
    is_reply = isinstance(reply, dict)
    sent_files = (
        [str(Path(item).resolve()) for item in (reply.get('files') or [])] if is_reply else []
    )
    expected = [
        resolved(f'attachments/voice/voice-{provider}.mp3'),
        resolved(f'attachments/chart-{provider}.png'),
    ]
    check(
        f'{provider}: the voice note and the image made this turn go out with the reply',
        sent_files == expected,
        reply,
    )
    check(
        f'{provider}: an old file the answer only names is not sent again',
        not any(item.endswith('old.png') for item in sent_files),
        sent_files,
    )
    check(
        f"{provider}: the sent image's syntax leaves the text, the caption stays",
        is_reply and 'chart-' not in reply['text'] and 'Xin chào anh' in reply['text'],
        reply,
    )
    bot_reply = answer_turn(provider, session_key, bot=DEDICATED_BOT)
    check(
        f'{provider}: a dedicated bot at full sends no turn files',
        not isinstance(bot_reply, dict) or bot_reply.get('files') == [],
        bot_reply,
    )

# The voice note speaks at the rate saved in settings.
check('voice_note.chosen_rate exists', callable(voice_note.__dict__.get('chosen_rate')))
import config as cfgmod  # noqa: E402

real_read_settings = cfgmod.read_settings
requested_rates = []


class _RecordingCommunicate:
    def __init__(self, text, voice, rate='+0%', **kw) -> None:
        requested_rates.append(rate)

    async def stream(self):
        yield {'type': 'audio', 'data': b'ID3x'}


def speak_once():
    requested_rates.clear()
    asyncio.run(voice_note._edge('xin chào', voice_note.VI_VOICE))


def unreadable_settings():
    raise OSError('unreadable')


sys.modules['edge_tts'] = types.SimpleNamespace(Communicate=_RecordingCommunicate)
try:
    for saved_rate, expected_rate in RATE_CASES:
        voice_section = {} if saved_rate is None else {'rate': saved_rate}
        cfgmod.read_settings = lambda section=voice_section: {'voice': section}
        speak_once()
        check(
            f'voice.rate {saved_rate!r}: Edge speaks at {expected_rate}',
            requested_rates == [expected_rate],
            requested_rates,
        )
    cfgmod.read_settings = unreadable_settings
    speak_once()
    check(
        'unreadable settings: the note is still made at +0%',
        requested_rates == ['+0%'],
        requested_rates,
    )
finally:
    cfgmod.read_settings = real_read_settings

own_source = Path(__file__).read_text(encoding='utf-8')
check(
    'no em or en dash in this file',
    chr(0x2014) not in own_source and chr(0x2013) not in own_source,
)

print()
if _fails:
    print(f'FAIL - test_channel_turn_files_agy_grok: {len(_fails)}: ' + ', '.join(_fails))
    sys.exit(1)
print('OK - test_channel_turn_files_agy_grok: all pass')
