"""The token saving system has to work on EVERY channel, not just the dashboard.

    python tests/run.py tiet_kiem_kenh_ngoai      (NO network)

The hole that was found: "Toàn bộ hệ thống Tiết kiệm hiện chỉ được nối vào ĐÚNG một chỗ:
handler WebSocket của trang dashboard."

True. Every `prepare(...)` call in `websocket_endpoint` passed a hard-coded "dashboard",
`_tg_answer_engine` never touched them, and `channels` in the config only listed
`["dashboard"]`. All three agreed perfectly, so a user picked Siêu tiết kiệm, Settings showed a
green "đã bật, có hiệu lực ngay", and every Telegram turn still sent the full CLAUDE.md plus
MEMORY.md.

The worst kind of break in this family: **no error, no warning, just a token bill that does not
shrink**, while shrinking it is the only thing the feature promises. Same family as the old
`provider_kinds` problem (see `config._no_rong_pham_vi_bo_nao`), this time hitting the CHANNEL
instead of the kind of brain.

Three layers are guarded, and the last one is the real one:
  1. Does the config list the channel.
  2. Are INSTALLED machines widened too (an old settings.json pinned ["dashboard"]).
  3. Run a REAL Telegram turn and see whether it takes the shortcut and uses the slim prompt.
"""

from _paths import SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tkkn-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-tkkn-brains-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import config as cfgmod  # noqa: E402
import fast_path_runtime  # noqa: E402
import adaptive_context_runtime  # noqa: E402
import main  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


SAVING_CANARIES = (
    ('canary', 'the shortcut (Siêu tiết kiệm)'),
    ('memory_canary', 'selective memory'),
    ('lazy_skill_canary', 'skills loaded on demand'),
)

# ------------------------------------------------------------------
# 1. Which channels the config lists
# ------------------------------------------------------------------
defaults = cfgmod._DEFAULT['context_runtime']
for key, label in SAVING_CANARIES:
    channels = defaults[key].get('channels') or []
    check(f'{label}: open to telegram', 'telegram' in channels)
    check(f'{label}: still keeps dashboard', 'dashboard' in channels)

# conversation_state is deliberately NOT opened: a Telegram chat already keeps its own thread
# (sess["or"] for API engines, session or thread for the two subscriptions). Adding a transcript
# to the system prompt would send the history TWICE, costing tokens and muddling the order.
check(
    'conversation state is NOT opened to telegram (no history sent twice)',
    'telegram' not in (defaults['conversation_state_canary'].get('channels') or []),
)

# ------------------------------------------------------------------
# 2. INSTALLED machines get widened too
# ------------------------------------------------------------------
# The half that is easiest to forget. `write_settings` writes back the WHOLE merged config, so
# the defaults of install day get frozen into settings.json, and `read_settings` lays the file
# OVER the defaults. Changing the defaults without widening old files would only reach brand-new
# installs, never machines already in use, which is exactly how the old problem played out.
old_settings = {
    'context_runtime': {
        key: {'channels': ['dashboard'], 'provider_kinds': ['api']} for key, _ in SAVING_CANARIES
    }
}
check('the widening helper reports a change', cfgmod._no_rong_pham_vi_bo_nao(old_settings) is True)
for key, _label in SAVING_CANARIES:
    check(
        f'an old settings.json gains telegram - {key}',
        'telegram' in old_settings['context_runtime'][key]['channels'],
    )
check(
    'widening does NOT remove a channel the user already has',
    'dashboard' in old_settings['context_runtime']['canary']['channels'],
)

# ------------------------------------------------------------------
# 3. A REAL Telegram turn
# ------------------------------------------------------------------
# The two parts above only prove the configuration. A correct configuration that nobody calls
# prepare() with is broken exactly as before, which IS the bug being fixed. So run a real turn
# and watch which path it takes.
calls = {'fast_prepare': [], 'p8_prepare': [], 'stream': [], 'stream_mcp': []}


def forget_calls(*kinds):
    for kind in kinds:
        calls[kind].clear()


class FakeFastPath:
    def __init__(self, action):
        self.action = action

    def prepare(
        self,
        trace,
        objective,
        brain,
        channel,
        provider,
        model,
        kind,
        co_dinh_kem,
        lang='',
        lang_tra_loi='',
    ):
        # `lang` arrived when the shortcut gate began looking up vocabulary per language. It is
        # recorded so the test can show the SETTLED language reaches the gate, rather than the gate
        # guessing again from the question; guessing from one short sentence is where it errs most.
        calls['fast_prepare'].append(
            {'channel': channel, 'objective': objective, 'lang': lang, 'lang_tra_loi': lang_tra_loi}
        )
        if self.action != 'execute':
            return fast_path_runtime.FastPathPlan('legacy', 'test', 'legacy')
        capsule = (
            {'role': 'system', 'content': 'CAPSULE NHỎ'},
            {'role': 'user', 'content': objective},
        )
        return fast_path_runtime.FastPathPlan(
            'execute', 'test', 'fast', messages=capsule, reservation_id='r1', capsule_hash='h1'
        )


class FakePhase8:
    def __init__(self, action, prompt=''):
        self.action = action
        self.prompt = prompt

    def prepare(
        self,
        trace,
        objective,
        brain,
        session_id,
        messages,
        channel,
        provider,
        model,
        kind,
        base_builder,
    ):
        calls['p8_prepare'].append({'channel': channel, 'messages': list(messages)})
        return adaptive_context_runtime.AdaptiveContextPlan(
            self.action, 'test', system_prompt=self.prompt
        )


def replying(*events):
    async def stream():
        for event in events:
            yield event

    return stream()


def fake_stream(prov, key, model, messages, reasoning='off'):
    calls['stream'].append([dict(m) for m in messages])
    return replying(
        {'type': 'text', 'content': '4 ạ.'}, {'type': 'usage', 'input': 12, 'output': 3}
    )


async def fake_stream_with_tools(
    prov, key, model, messages, reasoning='off', brain=None, force_lazy=False, mode='full', **kw
):  # owner_sid, owner_chat, coding_row
    calls['stream_mcp'].append([dict(m) for m in messages])
    return replying(
        {'type': 'text', 'content': 'Đường đầy đủ.'}, {'type': 'usage', 'input': 900, 'output': 5}
    )


class PassingVerdict:
    status = 'ok'

    def trace_report(self=None):
        return {}


main._api_stream = fake_stream
main._api_stream_mcp = fake_stream_with_tools
main._QUALITY_GATE.evaluate = lambda *a, **k: PassingVerdict()


def telegram_turn(sess=None, question='2+2 bằng mấy'):
    chat_state = sess if sess is not None else {'last': None, 'sent': set(), 'or': None}
    return asyncio.run(
        main._tg_answer_engine(
            question,
            {'chat_id': '1', 'chat_type': 'private'},
            None,
            chat_id='1',
            sess=chat_state,
            brain='brain',
            mcfg={},
            prov='openrouter',
            kind='api',
            api_key='k',
            api_model='m',
        )
    )


def first_system_prompt():
    return calls['stream_mcp'][0][0]['content']


# 3a. The shortcut TAKES the turn: one model call, no tools.
forget_calls('fast_prepare', 'stream', 'stream_mcp')
main._FAST_PATH = FakeFastPath('execute')
main._ADAPTIVE_CONTEXT = FakePhase8('legacy')
reply = telegram_turn()

check('CANARY: the Telegram turn DOES consult the shortcut', len(calls['fast_prepare']) == 1)
check(
    'and carries the SETTLED language, without making the gate guess again',
    calls['fast_prepare'][0].get('lang') == 'vi',
)
# Owner, 2026-11-15: "let the model handle the language". With nothing pinned the capsule names
# no reply language ("Reply in the user's language") instead of the detector's guess; a pin still
# reaches it (checked below).
check(
    'with nothing pinned the shortcut does not force a reply language',
    calls['fast_prepare'][0].get('lang_tra_loi') == '',
)
check(
    "CANARY: it asks with channel 'telegram', not 'dashboard'",
    calls['fast_prepare'] and calls['fast_prepare'][0]['channel'] == 'telegram',
)
# A language requested inside the message is a real decision and does reach the shortcut.
# (Since 2026-11-15 settings name no reply language; that setting only covers the interface.)
# The checks after this one count the FIRST turn's calls only, so they are put back afterwards.
first_turn_calls = {kind: list(entries) for kind, entries in calls.items()}
forget_calls('fast_prepare')
telegram_turn(question='please answer in English: what is 2+2')
check(
    'a language the user asks for in the message reaches the shortcut',
    calls['fast_prepare'] and calls['fast_prepare'][0].get('lang_tra_loi') == 'en',
)
for kind, entries in first_turn_calls.items():
    calls[kind][:] = entries
check('the shortcut answers straight away', isinstance(reply, dict) and '4 ạ.' in reply['text'])
check('the shortcut makes EXACTLY one model call', len(calls['stream']) == 1)
check(
    'the shortcut uses the small capsule, not CLAUDE.md',
    calls['stream'] and calls['stream'][0][0]['content'] == 'CAPSULE NHỎ',
)
check('CANARY: on the shortcut the full engine is NOT touched', calls['stream_mcp'] == [])

# 3b. The shortcut DECLINES: fall back to the full engine, the answer is not lost.
forget_calls('fast_prepare', 'stream', 'stream_mcp')
main._FAST_PATH = FakeFastPath('legacy')
reply = telegram_turn()
check(
    'the shortcut declines -> there is still an answer',
    isinstance(reply, dict) and 'Đường đầy đủ.' in reply['text'],
)
check('only then is the full engine used', len(calls['stream_mcp']) == 1)

# 3c. Phase 8 replaces the full prompt with selected sources.
forget_calls('p8_prepare', 'stream_mcp')
main._FAST_PATH = FakeFastPath('legacy')
main._ADAPTIVE_CONTEXT = FakePhase8('use', 'PROMPT GỌN CỦA PHASE 8')
telegram_turn(sess={'last': None, 'sent': set(), 'or': None})

check('CANARY: the Telegram turn DOES consult Phase 8', len(calls['p8_prepare']) == 1)
check(
    "Phase 8 is also told channel 'telegram'",
    calls['p8_prepare'] and calls['p8_prepare'][0]['channel'] == 'telegram',
)
check(
    'the slim prompt is really used',
    calls['stream_mcp'] and 'PROMPT GỌN CỦA PHASE 8' in first_system_prompt(),
)
check(
    'CANARY: CLAUDE.md is NO longer sent along',
    calls['stream_mcp'] and 'Nguyên tắc phản hồi' not in first_system_prompt(),
)
# No transcript goes to Phase 8: the Telegram chat keeps its own thread.
check(
    'no history is pushed to Phase 8 (no double sending)',
    calls['p8_prepare'] and calls['p8_prepare'][0]['messages'] == [],
)

# 3d. Phase 8 declines: the turn still runs, nothing is blocked.
forget_calls('stream_mcp')
main._ADAPTIVE_CONTEXT = FakePhase8('legacy')
reply = telegram_turn()
check(
    'Phase 8 declines -> the turn still runs with the full prompt',
    isinstance(reply, dict) and 'Đường đầy đủ.' in reply['text'],
)

# 3e. A schedule command is NOT hijacked by the shortcut.
forget_calls('fast_prepare')
main._FAST_PATH = FakeFastPath('execute')
real_cancel_action = main._schedule_cancel_action


async def fake_cancel_action(text, brain):
    # The exact shape _schedule_cancel_reply reads: handled plus result, not "reply".
    return {'calls': ['naota_schedule:huy'], 'handled': True, 'result': 'Đã huỷ lịch.'}


main._schedule_cancel_action = fake_cancel_action
reply = telegram_turn(question='huỷ lịch nhắc sáng mai')
check(
    'CANARY: a schedule command is answered by the schedule gateway, not the shortcut',
    isinstance(reply, dict) and 'huỷ' in reply['text'].lower(),
)
check('and the shortcut is NOT consulted for that turn', calls['fast_prepare'] == [])
main._schedule_cancel_action = real_cancel_action

# ------------------------------------------------------------------
# 4. The source: no place left that pins "dashboard" for other channels
# ------------------------------------------------------------------
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
outside_turn = main_source[main_source.index('async def _tg_answer_engine') :]
check(
    'an outside-channel turn passes the channel VARIABLE to the shortcut',
    'root = _brain_root(brain)' in outside_turn
    and '_FAST_PATH.prepare, runtime_trace, text, root, channel, prov' in outside_turn,
)
check(
    'an outside-channel turn passes the channel VARIABLE to Phase 8',
    'str(conv_sid or chat_id), [], channel, prov' in outside_turn,
)


# The shortcut core has to be SEPARATE from the WebSocket, or other channels cannot reuse it.
def shortcut_core_body():
    start = main_source.index('async def _fast_path_core(')
    return main_source[start : main_source.index('async def _execute_fast_path(')]


check(
    'the shortcut core does not depend on ws',
    'async def _fast_path_core(' in main_source
    and 'ws' not in shortcut_core_body().replace('gui_stream', ''),
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả xanh.')
