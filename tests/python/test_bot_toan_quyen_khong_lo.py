"""Full-access customer bots never leak technical text, and never change the owner's model.

    python tests/run.py bot_toan_quyen_khong_lo      (offline)

A bot set to "Toàn quyền" goes through the same engine path as the owner, and two parts of that
path were built with only the owner in mind:
  1. `_tg_ket` appended "⚠ Có lỗi giữa lượt: ..." and the Codex model warning to the reply. That is
     useful to the owner on Telegram and wrong in a customer group, so for a bot both now land in
     `canh_bao`, which the owner reads in the bot log.
  2. When a model was missing from the Codex catalog, the turn "healed" itself by rewriting the
     owner's MAIN model. For a bot that model belongs to its Agent, so a customer chat ended up
     changing the owner's own brain.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-toanquyen-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import main  # noqa: E402

failed = []


def check(label, passed, detail=''):
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else f'  [{str(detail)[:300]}]'))
    if not passed:
        failed.append(label)


def region_before(text, marker, width):
    """The `width` characters that come right before `marker` in `text`."""
    at = text.index(marker)
    return text[at - width : at]


# 1. How _tg_ket assembles a reply for the owner and for a customer.
ANSWER = 'Dạ còn hàng ạ'
MODEL_WARNING = "⚠ Model 'x' đã tự đổi.\n\n"
owner_reply = main._tg_ket(ANSWER, ['a.jpg'], MODEL_WARNING, ['hub sập'])
customer_reply = main._tg_ket(ANSWER, ['a.jpg'], MODEL_WARNING, ['hub sập'], khach=True)
customer_notes = customer_reply.get('canh_bao', '')

check(
    'owner channel unchanged: warning on top, mid-turn error at the bottom',
    owner_reply['text'].startswith('⚠ Model')
    and owner_reply['text'].endswith('⚠ Có lỗi giữa lượt: hub sập')
    and 'canh_bao' not in owner_reply,
    owner_reply,
)
check(
    'customer bot: the reply is only the answer', customer_reply['text'] == ANSWER, customer_reply
)
# Files produced during a turn belong to the owner, never to a customer (see test_bot_no_turn_files.py).
check(
    'customer bot: no engine-gathered file rides along',
    customer_reply['files'] == [],
    customer_reply,
)
check('owner channel keeps its files', owner_reply['files'] == ['a.jpg'], owner_reply)
check(
    'customer bot: warning and error go to canh_bao for the bot log',
    "Model 'x'" in customer_notes and 'hub sập' in customer_notes,
    customer_reply,
)
check(
    'customer bot, clean turn: no canh_bao at all',
    'canh_bao' not in main._tg_ket('Dạ', [], '', [], khach=True),
)

# 2. The wiring inside the engine core.
main_code = (SERVER / 'main.py').read_text(encoding='utf-8')
engine_core = main_code[
    main_code.index('async def _tg_answer_engine(') : main_code.index('async def _tg_help_text(')
]
# All branches (Codex, Claude Code, the API engines, Antigravity CLI, Grok Build) reply via one helper.
reply_returns = engine_core.count('return _engine_reply(')
check(
    'every reply of the engine core marks a full-access bot as a customer turn',
    engine_core.count('_tg_ket(') == 1
    and engine_core.count('khach=turn.bot_full)') == 1
    and reply_returns == 4,
    reply_returns,
)
SELF_HEAL = '_set_main_model(settings, "openai-oauth", model)'
before_heal = region_before(engine_core, SELF_HEAL, 400)
check(
    "the Codex model self-heal never writes the owner's main model for a bot (nor an agent turn)",
    'owner_model = not turn.bot_full and not turn.agent\n        if owner_model:' in before_heal,
    before_heal,
)
# The dashboard WebSocket path had the same overwrite. A session with a pinned model (agent chats
# pin their agent's model) only repairs that pin; the owner's main model is rewritten only when
# the outdated model came from it.
websocket_code = main_code[main_code.index('async def websocket_endpoint(') :]
wide_window = region_before(websocket_code, SELF_HEAL, 900)
near_window = region_before(websocket_code, SELF_HEAL, 200)
check(
    "dashboard Codex self-heal: a pinned session fixes its pin, not the owner's main model",
    # The store write happens in a worker thread (performance stage 3); both spellings are one call.
    (
        't.store.set_pinned_model(t.sid, "openai-oauth", model)' in wide_window
        or 'asyncio.to_thread(t.store.set_pinned_model, t.sid, "openai-oauth", model)'
        in wide_window
    )
    and 'else:' in near_window,
    wide_window,
)
runtime_file = SERVER / 'chatbot_runtime.py'
check(
    'chatbot_runtime puts canh_bao in the bot log',
    "(out or {}).get('canh_bao')" in runtime_file.read_text(encoding='utf-8'),
)

# main.py deliberately keeps one em dash (inside a regex that parses memory lines), so it is skipped.
for path in (runtime_file, Path(__file__)):
    check(f'no em dash in {path.name}', chr(0x2014) not in path.read_text(encoding='utf-8'))

print()
if failed:
    print(f'ĐỎ {len(failed)} mục: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả xanh.')
