"""Customer bots may hop to the next model when theirs runs out of quota, if the owner allows it.

    python tests/run.py bot_quota_fallback      (offline, no real CLI is started)

Background: a Zalo bot on Antigravity kept failing with "Individual quota reached" even though other
models were connected, because `_tg_answer` excluded every customer bot (`not bot`) from the quota
hop. Each bot now carries a `quota_fallback` switch. When it is on, the very same bot record moves to
the next route in the Models order (so its Agent and access level come along), a turn that already
used a tool is not replayed, and the routing notice stays hidden from the customer. When it is off,
which is the default, the bot stays on its model and passes the error on. Owner channels hop as before.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-bot-quota-fallback-'))

import chatbot_store  # noqa: E402
import main  # noqa: E402
import model_routing  # noqa: E402

failures = []


def check(label, passed, detail=''):
    shown = f'  [{str(detail)[:300]}]' if not passed and detail else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


AGY = 'antigravity-cli'
QUOTA_ERROR = '⚠ Antigravity: Individual quota reached. Try again later.'
SHOP_REPLY = 'Dạ, shop còn hàng ạ.'
MODEL_SETTINGS = {
    'order': [AGY, 'groq'],
    'main': {'provider': AGY, 'model': 'gemini-3.8-pro'},
    'groq_api_key': 'gsk_test',
    'profiles': {'groq': {'model': 'llama-4', 'reasoning': 'off'}},
}
AGY_ROUTE = (AGY, 'agy', '', 'gemini-3.8-pro')

engine_calls = []
progress_lines = []
originals = {}


def swap(owner, attr, replacement):
    """Replace an attribute for this test, remembering the first original value."""
    originals.setdefault((id(owner), attr), (owner, attr, getattr(owner, attr)))
    setattr(owner, attr, replacement)


def forget_rests():
    model_routing.clear_rest(AGY, 'main')
    for marks in (main._PIN_LIMITED, main._SIGNED_OUT, main._SIGNED_OUT_TOLD):
        marks.clear()


def fresh_start():
    """Each scenario begins with no rested model and an empty call log."""
    forget_rests()
    engine_calls.clear()
    progress_lines.clear()


def providers_called():
    return [call[0] for call in engine_calls]


def routing_notices():
    return [line for line in progress_lines if '↻' in str(line)]


async def quota_then_answer(text, meta, progress, *, prov, bot=None, **_kw):
    """Antigravity is out of quota; any other provider answers normally."""
    record = bot or {}
    engine_calls.append((prov, record.get('id'), record.get('muc_quyen')))
    if prov == AGY:
        return QUOTA_ERROR
    return {'text': SHOP_REPLY, 'files': []}


async def tool_then_quota(text, meta, progress, *, prov, **_kw):
    """Starts a real tool call, then hits the quota wall."""
    engine_calls.append((prov, None, None))
    await progress('⚙ Đang dùng công cụ: zalo_send_message')
    return QUOTA_ERROR


async def record_progress(line):
    progress_lines.append(line)


async def say_nothing(*_a, **_k):
    return ''


def ask(text, chat_id, bot=None, channel='zalo'):
    return asyncio.run(
        main._tg_answer(
            text, {'chat_id': chat_id}, record_progress, channel=channel, bot=bot, ghi_kho=False
        )
    )


SALES_BOT = {
    'id': 'b1',
    'slug': 'shop',
    'brain': 'brain',
    'muc_quyen': 'read_docs',
    'agent': {'brain': 'brain', 'slug': 'sales'},
}
SALES_BOT_HOPPING = dict(SALES_BOT, quota_fallback=True)


def scenario_switch_off():
    fresh_start()
    reply = ask('Shop còn hàng không?', 'c1', SALES_BOT)
    check(
        'switch off: the bot does not move to another model',
        providers_called() == [AGY],
        engine_calls,
    )
    check(
        'switch off: the customer gets the error as before',
        isinstance(reply, str) and 'quota' in reply,
        reply,
    )


def scenario_switch_on():
    fresh_start()
    reply = ask('Shop còn hàng không?', 'c2', SALES_BOT_HOPPING)
    check(
        'switch on: the turn moves to the next model of the order',
        providers_called() == [AGY, 'groq'],
        engine_calls,
    )
    same_bot = engine_calls[-1][1:] == ('b1', 'read_docs') if engine_calls else False
    check('the same bot answers there (its record, Agent and access level)', same_bot, engine_calls)
    check(
        'the customer gets the real answer',
        isinstance(reply, dict) and reply.get('text') == SHOP_REPLY,
        reply,
    )
    check('the customer never sees the routing line', not routing_notices(), progress_lines)
    check(
        'the model out of quota rests, so the next turns start elsewhere',
        bool(main._PIN_LIMITED.get(AGY)),
        main._PIN_LIMITED,
    )


def scenario_tool_already_used():
    fresh_start()
    swap(main, '_tg_answer_engine', tool_then_quota)
    reply = ask('Gửi báo giá giúp mình', 'c3', SALES_BOT_HOPPING)
    check(
        'switch on, tool already called: no second run',
        providers_called() == [AGY] and isinstance(reply, str),
        engine_calls,
    )


def scenario_owner_channel():
    fresh_start()
    swap(main, '_tg_answer_engine', quota_then_answer)
    reply = ask('Doanh thu hôm nay?', 'owner1', None, channel='telegram')
    check(
        'owner: the turn moves on as before',
        providers_called() == [AGY, 'groq'] and isinstance(reply, dict),
        engine_calls,
    )
    check('owner: one line says why', len(routing_notices()) == 1, progress_lines)


try:
    swap(main.cfgmod, 'read_settings', lambda: {'model': MODEL_SETTINGS})
    swap(main, '_routing_connected_ids', lambda _s: [AGY, 'groq'])
    swap(main.inbox, 'add', lambda text, **kw: {})
    swap(main, '_tg_answer_engine', quota_then_answer)
    swap(main, '_chat_provider_bot', lambda _m, _b: AGY_ROUTE)
    swap(main, '_chat_provider_kenh', lambda _m, _c, _k='': AGY_ROUTE)
    swap(main, '_record_quality_shadow', lambda *a, **k: None)
    swap(main, '_canh_bao_hua_suong', say_nothing)

    scenario_switch_off()
    scenario_switch_on()
    scenario_tool_already_used()
    scenario_owner_channel()
finally:
    forget_rests()
    for owner, attr, value in originals.values():
        setattr(owner, attr, value)


def read_source(path):
    return path.read_text(encoding='utf-8')


# The switch lives on each bot record, starts off, and the bot page sends it.
check('a bot without the switch has it off', chatbot_store.quota_fallback_on({}) is False)
check('the store accepts the switch from the form', 'quota_fallback' in chatbot_store._PATCHABLE)

store_code = read_source(SERVER / 'chatbot_store.py')
check(
    "a new bot keeps the form's value",
    "'quota_fallback': clean_bat(field('quota_fallback'))" in store_code,
)
check('an edit keeps it', "'quota_fallback': _switch('quota_fallback')" in store_code)

main_code = read_source(SERVER / 'main.py')
check(
    'creating a bot accepts it',
    'quota_fallback: str = Form("")' in main_code
    and '"quota_fallback": quota_fallback' in main_code,
)

page_code = read_source(ROOT / 'dashboard/chatbots.js')
has_tick_row = bool(re.search(r"tickRow\(\s*'cbQuotaFallback',", page_code))
sends_flag = "quota_fallback: flag(tickOf('#cbQuotaFallback'))" in page_code
flag_helper = "const flag = (on) => (on ? '1' : '0');" in page_code
check('the bot page has the switch and sends it', has_tick_row and sends_flag and flag_helper)

for lang in ('vi', 'en'):
    words = json.loads(read_source(ROOT / f'dashboard/i18n/{lang}.json'))
    check(
        f'its words exist in {lang}',
        bool(words.get('cb.quota_fallback')) and bool(words.get('cb.hint_quota_fallback')),
    )

if failures:
    print(f'\nFAIL - test_bot_quota_fallback: {len(failures)}')
    raise SystemExit(1)
print('\nOK - test_bot_quota_fallback: all pass')
