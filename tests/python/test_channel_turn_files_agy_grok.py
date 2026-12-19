"""Files made during a channel turn on Antigravity CLI or Grok Build reach the chat (voice, images).

    python tests/run.py channel_turn_files      (offline, fake engines)

`main._tg_answer_engine` already gathered what a Codex or Claude Code turn wrote or embedded
(`channel_context.collect_turn_files`), and Telegram and the other channels post those files after
the text. The Antigravity CLI and Grok Build branches answered with `"files": []` instead, so a
voice note from `naota_voice_note` was saved under attachments/voice/ and linked in the stored
reply but never arrived on the owner's Telegram. Separately, voice notes must use the saved
`voice.rate` setting; voice_note._edge used to ignore it and always ask for "+0%".
"""

import _paths  # noqa: F401
import asyncio
import os
import sys
import tempfile
import types
from pathlib import Path

for env_name, prefix in (('NAOTA_STATE_DIR', 'turnfiles'), ('BRAINS_DIR', 'turnfiles-brains')):
    os.environ[env_name] = tempfile.mkdtemp(prefix=f'naota-{prefix}-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import fast_path_runtime  # noqa: E402
import main  # noqa: E402
import voice_note  # noqa: E402
import config  # noqa: E402

failures = []

# (provider id, key of the CLI object in the Telegram session dict)
ENGINES = (('antigravity-cli', 'antigravity'), ('grok-cli', 'grok'))
DEDICATED_BOT = {
    'id': 'b1',
    'name': 'Shop',
    'brain': 'brain',
    'muc_quyen': 'full',
    'agent': {'brain': 'brain', 'slug': 'lan'},
}
# What the settings hold for voice.rate, and the rate Edge should then be asked for.
# None means the key is absent; anything not shaped like "+N%" / "-N%" falls back to +0%.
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
    note = '' if cond else f'  [{str(detail)[:300]}]'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


class AlwaysLegacyPath:
    """Routes every turn down the ordinary engine path, never the fast path."""

    def prepare(self, *_args, **_kwargs):
        return fast_path_runtime.FastPathPlan('legacy', 'test', 'legacy')


def do_nothing(*_args, **_kwargs):
    return None


main._FAST_PATH = AlwaysLegacyPath()
for hub_hook in ('_apply_antigravity_hub', '_apply_grok_hub'):
    setattr(main, hub_hook, do_nothing)
main._plan_account_apply = lambda *_args, **_kwargs: 'main'

BRAIN_ROOT = Path(main._brain_root('brain'))
ATTACHMENTS = BRAIN_ROOT / 'attachments'
ATTACHMENTS.mkdir(parents=True, exist_ok=True)
PNG_BYTES = b'\x89PNG' + b'0' * 50
# Old picture the answer links to in passing. Its mtime is the epoch, so it predates the turn
# and must not be posted again.
STALE_IMAGE = ATTACHMENTS / 'old.png'
STALE_IMAGE.write_bytes(PNG_BYTES)
os.utime(STALE_IMAGE, (1, 1))


class ScriptedCli:
    """Stands in for AntigravityCLI / GrokCLI. One tool call writes a voice note and a chart,
    and the final answer embeds both, plus the stale image."""

    def __init__(self, name) -> None:
        self.name = name
        self.session_id = 'thread-1'

    def is_available(self):
        return True

    async def query(self, prompt):
        voice_path = f'attachments/voice/voice-{self.name}.mp3'
        chart_path = f'attachments/chart-{self.name}.png'
        tool_input = {'text': 'xin chào'}
        yield {'type': 'tool_call', 'name': 'naota_voice_note', 'id': '1', 'input': tool_input}
        (ATTACHMENTS / 'voice').mkdir(parents=True, exist_ok=True)
        (BRAIN_ROOT / voice_path).write_bytes(b'ID3' + b'0' * 200)
        (BRAIN_ROOT / chart_path).write_bytes(PNG_BYTES)
        yield {'type': 'tool_result', 'id': '1', 'content': f'saved at {voice_path}'}
        text = (
            f'Dạ đây ạ.\n\n[🔊 Tin thoại]({voice_path})\n\nXin chào anh. '
            f'![biểu đồ]({chart_path}) Xem thêm ![cũ](attachments/old.png)'
        )
        yield {'type': 'final', 'content': text}


def run_turn(provider, session_key, bot=None):
    tg_session = {'last': None, 'sent': set(), 'or': None, session_key: ScriptedCli(provider)}
    update = {'chat_id': '1', 'chat_type': 'private'}
    turn = main._tg_answer_engine(
        'đọc cho anh nghe',
        update,
        None,
        chat_id='1',
        sess=tg_session,
        brain='brain',
        mcfg={},
        prov=provider,
        kind='cli',
        api_key='',
        api_model='m',
        bot=bot,
    )
    return asyncio.run(turn)


def absolute_in_brain(relative):
    return str((BRAIN_ROOT / relative).resolve())


for provider, session_key in ENGINES:
    reply = run_turn(provider, session_key)
    got_dict = isinstance(reply, dict)
    posted = []
    if got_dict:
        posted = [str(Path(item).resolve()) for item in reply.get('files') or []]
    wanted = [
        absolute_in_brain(f'attachments/voice/voice-{provider}.mp3'),
        absolute_in_brain(f'attachments/chart-{provider}.png'),
    ]
    check(
        f'{provider}: the voice note and the image made this turn go out with the reply',
        posted == wanted,
        reply,
    )
    check(
        f'{provider}: an old file the answer only names is not sent again',
        not any(item.endswith('old.png') for item in posted),
        posted,
    )
    check(
        f"{provider}: the sent image's syntax leaves the text, the caption stays",
        got_dict and 'chart-' not in reply['text'] and 'Xin chào anh' in reply['text'],
        reply,
    )
    bot_reply = run_turn(provider, session_key, bot=DEDICATED_BOT)
    check(
        f'{provider}: a dedicated bot at full sends no turn files',
        not isinstance(bot_reply, dict) or bot_reply.get('files') == [],
        bot_reply,
    )

# --- voice notes follow the saved speaking rate
check('voice_note.chosen_rate exists', callable(voice_note.__dict__.get('chosen_rate')))

original_read_settings = config.read_settings
rates_asked = []


class FakeCommunicate:
    """Replaces edge_tts.Communicate and remembers which rate it was built with."""

    def __init__(self, text, voice, rate='+0%', **_kwargs) -> None:
        rates_asked.append(rate)

    async def stream(self):
        yield {'type': 'audio', 'data': b'ID3x'}


def make_one_note():
    rates_asked.clear()
    asyncio.run(voice_note._edge('xin chào', voice_note.VI_VOICE))


def broken_settings():
    raise OSError('unreadable')


sys.modules['edge_tts'] = types.SimpleNamespace(Communicate=FakeCommunicate)
try:
    for saved, expected in RATE_CASES:
        voice_settings = {'rate': saved} if saved is not None else {}
        config.read_settings = lambda section=voice_settings: {'voice': section}
        make_one_note()
        check(
            f'voice.rate {saved!r}: Edge speaks at {expected}',
            rates_asked == [expected],
            rates_asked,
        )
    config.read_settings = broken_settings
    make_one_note()
    check(
        'unreadable settings: the note is still made at +0%',
        rates_asked == ['+0%'],
        rates_asked,
    )
finally:
    config.read_settings = original_read_settings

this_file = Path(__file__).read_text(encoding='utf-8')
check(
    'no em or en dash in this file',
    chr(0x2014) not in this_file and chr(0x2013) not in this_file,
)

print()
if failures:
    print(f'FAIL - test_channel_turn_files_agy_grok: {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('OK - test_channel_turn_files_agy_grok: all pass')
