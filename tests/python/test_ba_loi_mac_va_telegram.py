"""Three bugs a real user reported after installing Naota on a fresh macOS machine.

    python tests/run.py mac_va_telegram      (no network)

All three are the kind that never shows on a dev machine, because a dev machine already holds
exactly the state that hides them:

1. CHATGPT CONNECTED, CARD SAYS "0 MODELS". The card's number is read from `model.catalog` in
   settings, and the catalog is written only AFTER one successful live fetch. ChatGPT is the ONLY
   provider without a default catalog (Codex decides the model list, and Naota deliberately pins
   no version), so on a fresh machine the list is empty and nobody asks until the user opens the
   model picker. Older machines hid it only because a catalog was left from before.

2. BROKEN WITHOUT SAYING WHY. Every model fetch fails by returning `None` instead of raising, so
   the picker only had the generic "provider not connected or has no models", which tells nobody
   what to do. On macOS the usual cause is that Codex CLI is not installed.

3. TELEGRAM SHOWS NO COMMAND LIST ON "/". `setMyCommands` was called bare inside try/except, and
   Telegram refuses with HTTP 200 plus `{"ok": false}` rather than a network error, so there was
   nothing to catch and the code went on as if it had worked. On top of that only the default
   scope was set, and Telegram picks the NARROWEST scope present, so an old list set for
   `all_private_chats` hid the default list forever.

Also covered, the fix for the macOS cause one level down: background processes on macOS get
launchd's minimal PATH, so `claude`/`codex` installed through Homebrew (Apple Silicon:
/opt/homebrew/bin) or nvm come up "not found" even though they run fine in Terminal.
"""

from _paths import ROOT, SERVER  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-mactest-')

import claude_cli  # noqa: E402
import config as settings_store  # noqa: E402
import main  # noqa: E402
import telegram_bot  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


def run_on_loop(coroutine):
    return asyncio.get_event_loop().run_until_complete(coroutine)


def connect_chatgpt_with_empty_catalog():
    settings = settings_store.read_settings()
    settings['model']['openai_oauth'] = {
        'access_token': 'tok',
        'refresh_token': 'r',
        'account_id': 'acc',
        'plan': 'plus',
    }
    settings['model'].setdefault('catalog', {})['openai-oauth'] = []
    settings_store.write_settings(settings)


# ---- 1. Exactly what the user saw: connected, and the card says 0 models ----
connect_chatgpt_with_empty_catalog()
providers = {view['id']: view for view in main._providers_view(settings_store.read_settings())}
chatgpt_card = providers['openai-oauth']
check(
    'the scene is rebuilt: ChatGPT connected but holding no model yet',
    chatgpt_card['configured'] is True and chatgpt_card['models'] == [],
)
check(
    'CANARY: other providers have a fallback catalog, so they never show 0 models',
    all(
        len(providers[name]['models']) > 0
        for name in ('anthropic-cli', 'anthropic-api', 'openai', 'gemini')
    ),
)

# The dashboard must ask BY ITSELF in this situation instead of leaving the 0 sitting there.
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
check(
    'the Models page asks for the model list of a connected provider that is empty',
    'hoiModelConNo' in console_js
    and re.search(r'(\w+)\.configured && !\(\1\.models \|\| \[\]\)\.length', console_js)
    is not None,
)
check(
    'called straight from renderModels, without waiting for someone to open the picker',
    re.search(r'hoiModelConNo\(el, \w+\);', console_js).start()
    < console_js.index('async function hoiModelConNo('),
)
check(
    'CANARY: a missed ask STOPS there instead of redrawing and asking again forever',
    '_daHoiModel' in console_js
    and re.search(r'_daHoiModel\.add\(\w+\.id\)', console_js) is not None,
)
check(
    "signing in to ChatGPT allows asking again (the 'already asked' memory does not lock for good)",
    len(re.findall(r'_daHoiModel\.delete\([\'"]openai-oauth[\'"]\)', console_js)) >= 2,
)

# ---- 2. An empty list must say WHY, in a sentence someone can act on ----
model_settings = settings_store.read_settings()['model']
reason = main._why_no_models('openai-oauth', model_settings)
check(
    'connected but no Codex CLI found: names the exact step to take',
    'Codex' in reason and 'npm i -g @openai/codex' in reason,
    reason,
)
check('and mentions the way out for an unusual install location', 'NAOTA_CODEX_BIN' in reason)

real_creds = main.openai_oauth.valid_creds
try:
    main.openai_oauth.valid_creds = lambda: {}
    reason_signed_out = main._why_no_models('openai-oauth', model_settings)
finally:
    main.openai_oauth.valid_creds = real_creds
check(
    'not connected: says so, instead of blaming Codex',
    'Chưa kết nối ChatGPT' in reason_signed_out and 'npm i' not in reason_signed_out,
    reason_signed_out,
)

check(
    'an API provider without a key: says the key is missing',
    'API key' in main._why_no_models('openrouter', {}),
)
check(
    'nothing to say: stays quiet instead of inventing a reason',
    main._why_no_models('anthropic-cli', model_settings) == '',
)

# The reason has to REACH the user, not stop at the server.
listing = run_on_loop(main.provider_models_index('openai-oauth', refresh=True))
check(
    '/provider/models returns the reason along with an empty list',
    listing.get('live') is False and bool(listing.get('error')),
    listing,
)
check(
    'the model picker shows that reason instead of the generic sentence',
    re.search(r'error: \((\w+) && \1\.error\)', console_js) is not None
    and 'liveCache[selProv].error' in console_js,
)


# ---- 3. Telegram: the "/" command menu must get set, and a miss must be reported ----
class CannedResponse:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status_code = status

    def json(self):
        return self.payload


class RecordingClient:
    """Records every setMyCommands call and answers with a fixed reply."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def post(self, url, json=None):
        self.calls.append((url, json))
        return CannedResponse(self.reply)


class OfflineClient:
    async def post(self, url, json=None):
        raise OSError('mạng rớt')


def make_bot(commands=None):
    return telegram_bot.TelegramBot('123:ABC', '', answer_fn=None, commands=commands)


def set_menu(bot, client):
    run_on_loop(bot._day_menu_lenh(client))
    return client


owner_bot = make_bot()
accepted = set_menu(owner_bot, RecordingClient({'ok': True}))
scopes = [(body.get('scope') or {}).get('type', 'default') for _, body in accepted.calls]
check(
    'the menu is set for ALL THREE scopes, not only the default',
    scopes == ['default', 'all_private_chats', 'all_group_chats'],
    scopes,
)
check(
    'CANARY: all_private_chats is included (a narrow scope HIDING the default is the real bug)',
    'all_private_chats' in scopes,
)
check(
    'every call carries the full command list',
    all(len(body['commands']) == len(telegram_bot.BOT_COMMANDS) for _, body in accepted.calls),
)
check('a clean run reports no error', owner_bot.loi_menu_lenh == '')

# Telegram refusing means HTTP 200 plus ok:false. That is exactly what the old code swallowed.
refused_bot = make_bot()
set_menu(refused_bot, RecordingClient({'ok': False, 'description': 'BOT_COMMAND_INVALID'}))
check(
    'CANARY: ok:false (HTTP 200, no exception) is still caught as a failure',
    bool(refused_bot.loi_menu_lenh) and 'BOT_COMMAND_INVALID' in refused_bot.loi_menu_lenh,
    refused_bot.loi_menu_lenh,
)
check(
    'the message spells out the effect: the bot works, it just does not show the list itself',
    'gõ tay' in refused_bot.loi_menu_lenh,
)

offline_bot = make_bot()
set_menu(offline_bot, OfflineClient())
check(
    'a dropped network lands in the same error slot without blowing up',
    'OSError' in offline_bot.loi_menu_lenh,
)

telegram_source = (SERVER / 'telegram_bot.py').read_text(encoding='utf-8')
check(
    'CANARY: nothing calls setMyCommands while ignoring the result any more',
    telegram_source.count('setMyCommands') == 1  # a single call site, inside _day_menu_lenh
    and "answer.get('ok')" in telegram_source,
)
check(
    'the bot start-up goes through that function',
    'await self._day_menu_lenh(client)' in telegram_source,
)

# The error must reach the interface, for the owner's bot and for dedicated bots.
check(
    '/telegram/status reports the command menu error',
    '"loi_menu_lenh"' in (SERVER / 'main.py').read_text(encoding='utf-8'),
)
check(
    'the Chatbot page reports it too',
    'loi_menu_lenh' in (SERVER / 'chatbot_runtime.py').read_text(encoding='utf-8'),
)
app_js = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')
check('the Telegram block in Settings shows that error', 'loi_menu_lenh' in app_js)
check(
    'the dedicated bot card shows that error',
    'loi_menu_lenh' in (ROOT / 'dashboard' / 'chatbots.js').read_text(encoding='utf-8'),
)

# A dedicated bot keeps the customer menu it was given instead of falling back to the admin one.
customer_bot = make_bot(commands=[{'command': 'help', 'description': 'Bot này giúp được gì'}])
customer_calls = set_menu(customer_bot, RecordingClient({'ok': True}))
check(
    'CANARY: a menu passed in is not replaced by the admin menu',
    all(len(body['commands']) == 1 for _, body in customer_calls.calls),
)

# ---- 4. macOS: finding binaries outside the minimal PATH of background processes ----
LAUNCHD_PATH = '/usr/bin:/bin:/usr/sbin:/sbin'
original_path = os.environ.get('PATH', '')
install_dir = tempfile.mkdtemp(prefix='naota-brew-')
try:
    # The macOS scene: launchd's PATH, with the binary sitting in a Homebrew folder.
    os.environ['PATH'] = LAUNCHD_PATH
    check(
        'CANARY: with the minimal PATH shutil.which finds NOTHING, the root of the bug',
        shutil.which('codex') is None,
    )
    search_path = claude_cli._duong_dan_tim_binary()
    for folder in ('/opt/homebrew/bin', '/usr/local/bin'):
        check(f'the search path includes {folder}', folder in search_path)
    user_bin = str(claude_cli._home_dir() / '.local' / 'bin')
    check(
        "the user's own install folder (~/.local/bin) is included",
        user_bin in search_path or '/.local/bin' in search_path,
    )
    check(
        'the real PATH still comes FIRST, priority unchanged',
        search_path.startswith(LAUNCHD_PATH),
    )

    # A real binary in a folder outside PATH must be found.
    fake_codex = Path(install_dir) / 'codex'
    fake_codex.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    fake_codex.chmod(0o755)
    extra_dirs = claude_cli._THU_MUC_BIN_THEM
    try:
        claude_cli._THU_MUC_BIN_THEM = (install_dir,)
        check(
            'tim_binary looks into an install folder outside PATH',
            claude_cli.tim_binary('codex') == str(fake_codex),
        )
    finally:
        claude_cli._THU_MUC_BIN_THEM = extra_dirs
    check(
        'with nothing there it still returns None instead of inventing a path',
        claude_cli.tim_binary('khong-ton-tai-dau-ca') is None,
    )
finally:
    os.environ['PATH'] = original_path

cli_source = (SERVER / 'claude_cli.py').read_text(encoding='utf-8')
check(
    'CANARY: both claude and codex use the wider search',
    "tim_binary('claude')" in cli_source and "tim_binary('codex')" in cli_source,
)
check(
    'CANARY: no bare shutil.which left for those two binaries',
    "shutil.which('claude')" not in cli_source and "shutil.which('codex')" not in cli_source,
)

print()
if failed:
    print(f'{len(failed)} test HỎNG: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả test mac_va_telegram đã qua.')
