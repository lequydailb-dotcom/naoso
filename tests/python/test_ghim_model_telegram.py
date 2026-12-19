"""Telegram giữ được model riêng: đổi model trên web không kéo điện thoại đổi theo.

    python tests/run.py ghim_model_telegram      (KHÔNG cần mạng)

Yêu cầu: ghim một model cho Telegram, đổi model trên web thì Telegram vẫn giữ. Đọc code thì hai bên
dính nhau theo CẢ HAI chiều: `_tg_answer` lấy model.main, còn lệnh /model trên Telegram ghi thẳng
vào model.main, tức là đổi trên điện thoại cũng đổi luôn trên web.

Cách đã chốt: mặc định vẫn "theo model chính" (người đang dùng không thấy gì khác), chỉ ghim khi
chọn. Đã ghim thì /model trên Telegram sửa ô của Telegram, và /status nói rõ là đang ghim. Điện
thoại không có banner như web, nên một ghim hỏng mà không ai báo là hỏng trong im lặng.

(model-routing-spec 2.5): each pin belongs to ONE Telegram chat. /model in a chat pins only that
chat and no longer touches the main model; chats with no pin follow the main model of the web.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tgghim-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import config as cfgmod  # noqa: E402
import main  # noqa: E402

failures = []


def check(name, cond, detail=''):
    tail = f'  [{detail}]' if detail and not cond else ''
    print(f"{'ok  ' if cond else 'FAIL'} {name}{tail}")
    if not cond:
        failures.append(name)


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def model_cfg():
    return cfgmod.read_settings()['model']


def configure(main_prov='anthropic-cli', main_model='sonnet', tg_prov='', tg_model='', key=''):
    settings = cfgmod.read_settings()
    settings['model']['main'] = {'provider': main_prov, 'model': main_model}
    settings['model']['telegram'] = {'provider': tg_prov, 'model': tg_model}
    if key:
        settings['model']['openrouter_key'] = key
    cfgmod.write_settings(settings)
    return model_cfg()


def route(cfg, channel, chat=None):
    if chat is None:
        return main._chat_provider_kenh(cfg, channel)
    return main._chat_provider_kenh(cfg, channel, chat)


def tg(command, arg, chat='1'):
    return run(main._tg_command(command, arg, chat=chat)) or {}


def chat_pins(cfg):
    return cfg.get('telegram_chats') or {}


# === 1. Mặc định: theo model chính, không ai thấy khác gì ===
cfg = model_cfg()
check(
    'settings có ô telegram, để rỗng nghĩa là theo model chính',
    'telegram' in cfg and not (cfg['telegram'] or {}).get('provider'),
    cfg.get('telegram'),
)
cfg = configure('anthropic-cli', 'opus')
check(
    'chưa ghim thì Telegram dùng đúng model chính',
    route(cfg, 'telegram')[0] == 'anthropic-cli' and route(cfg, 'telegram')[3] == 'opus',
)

# === 2. Đã ghim thì web đổi gì cũng mặc ===
cfg = configure('anthropic-cli', 'opus', 'openrouter', 'openai/gpt-4o-mini', key='sk-or-test')
prov, kind, key, model = route(cfg, 'telegram')
check(
    'đã ghim thì Telegram chạy model ghim thay vì model chính',
    prov == 'openrouter' and model == 'openai/gpt-4o-mini',
    (prov, model),
)
cfg = configure('anthropic-cli', 'haiku', 'openrouter', 'openai/gpt-4o-mini', key='sk-or-test')
check(
    'CANARY: đổi model chính trên web KHÔNG làm Telegram đổi theo',
    route(cfg, 'telegram')[3] == 'openai/gpt-4o-mini',
)
# Ghim chỉ thuộc kênh Telegram; web, CLI, Zalo vẫn theo model chính.
check(
    'web/CLI/Zalo vẫn dùng model chính, không theo ghim của Telegram',
    route(cfg, 'cli')[0] == 'anthropic-cli' and route(cfg, 'zalo')[0] == 'anthropic-cli',
)

# === 3. Ghim hỏng thì quay về model chính, kênh không chết ===
configure('anthropic-cli', 'opus', 'openrouter', 'openai/gpt-4o-mini', key='')
settings = cfgmod.read_settings()
settings['model']['openrouter_key'] = ''
cfgmod.write_settings(settings)
cfg = model_cfg()
check(
    'CANARY: xoá key của provider ghim thì lui về model chính, lượt chat vẫn chạy',
    route(cfg, 'telegram')[0] == 'anthropic-cli',
)
configure('anthropic-cli', 'opus', 'gemini-cli', 'gemini-2.5-pro')
check(
    'CANARY: provider đã bị gỡ khỏi app thì lúc đọc settings ô ghim tự về rỗng',
    not (model_cfg()['telegram'] or {}).get('provider'),
)

# === 4. Mỗi ghim thuộc về MỘT chat Telegram (model-routing-spec 2.5) ===
configure('anthropic-cli', 'opus')
reply = tg('model', 'ghim')
cfg = model_cfg()
check(
    '/model ghim khoá CUỘC TRÒ CHUYỆN NÀY vào model đang chạy',
    chat_pins(cfg).get('1') == {'provider': 'anthropic-cli', 'model': 'opus'},
    cfg.get('telegram_chats'),
)
check('câu trả lời báo web đổi sẽ không còn kéo theo', 'không còn kéo' in reply.get('reply', ''))
check('ghim của chat 1 không chạm tới chat 2', '2' not in chat_pins(cfg))
tg('model', 'sonnet')
cfg = model_cfg()
check(
    'CANARY: /model <tên> chỉ đổi ghim của chat đó, model chính KHÔNG bị đụng',
    cfg['telegram_chats']['1']['model'] == 'sonnet' and cfg['main']['model'] == 'opus',
    (cfg.get('telegram_chats'), cfg['main']),
)
check('chat 1 chạy theo model ghim', route(cfg, 'telegram', '1')[3] == 'sonnet')
check('chat 2 chưa ghim nên theo model chính', route(cfg, 'telegram', '2')[3] == 'opus')
check('/status ở chat 1 báo đang ghim riêng', 'ghim riêng' in tg('status', '').get('reply', ''))
check('menu /model ở chat 1 báo đang ghim', 'GHIM' in main._model_header('1'))
check('menu /model ở chat 2 báo đang theo model chính', 'GHIM' not in main._model_header('2'))
tg('model', 'theo')
check('/model theo gỡ ghim của chat đó', '1' not in chat_pins(model_cfg()))
check('rồi /status báo theo model chính', 'theo model chính' in tg('status', '').get('reply', ''))
# Khác bản cũ: đổi từ Telegram giờ CHỈ ghim chat đó, model chính không đổi.
tg('model', 'haiku')
cfg = model_cfg()
check(
    'chưa ghim mà gõ /model <tên> thì ghim chat đó, model chính giữ nguyên',
    cfg['main']['model'] == 'opus' and cfg['telegram_chats']['1']['model'] == 'haiku',
    (cfg['main'], cfg.get('telegram_chats')),
)
# Web đổi model chính: chat chưa ghim đổi theo, chat đã ghim đứng yên.
settings = cfgmod.read_settings()
main._set_main_model(settings, 'anthropic-cli', 'fable')
cfgmod.write_settings(settings)
cfg = model_cfg()
check('web đổi model chính thì chat chưa ghim đổi theo', route(cfg, 'telegram', '2')[3] == 'fable')
check('web đổi model chính thì chat đã ghim vẫn giữ', route(cfg, 'telegram', '1')[3] == 'haiku')

# === 5. Ràng buộc trong code ===
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
answer_src = main_src.split('async def _tg_answer(', 1)[1].split('\ndef _tg_ket(', 1)[0]
check(
    'CANARY: lượt của chủ trên Telegram đi qua _chat_provider_kenh kèm khoá của chat',
    '_chat_provider_kenh(mcfg, channel, str(chat_id))' in answer_src,
)
# Bot chuyên trách vẫn KHÔNG theo ghim của chủ: nhánh bot dùng _chat_provider_bot, chỉ nhánh chủ
# mới dùng _chat_provider_kenh.
bot_branch = (
    'if bot:\n        prov, kind, api_key, api_model = _chat_provider_bot(mcfg, bot)\n    else:\n'
    '        prov, kind, api_key, api_model = _owner_turn_route(mcfg, channel, chat_id, agent)'
)
check(
    'CANARY: bot chuyên trách KHÔNG theo ghim của chủ',
    bot_branch in answer_src
    and '    return _chat_provider_kenh(mcfg, channel, str(chat_id))' in answer_src,
)
callback_src = main_src.split('async def _tg_callback(', 1)[1].split('\nasync def _tg_command(', 1)[
    0
]
check(
    'bấm nút chọn model trên Telegram cũng ghi qua _tg_dat_model, đúng chat',
    '_tg_dat_model(settings, pid, picked, chat_key)' in callback_src,
)
check('/help có nhắc tới /model ghim', '/model ghim' in run(main._tg_help_text('brain')))
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
# (spec 2.5): the Models page dropped its Telegram box; Telegram follows MAIN and /model pins a chat.
check(
    'trang Models đã bỏ khối Model Telegram',
    'id="tgCard"' not in console_js and 'telegram: { provider: prov' not in console_js,
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures))
    raise SystemExit(1)
print('Tất cả xanh.')
