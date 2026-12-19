"""When ChatGPT Live runs out of quota, a call hops to the next account, then to another path.

    python tests/run.py voice_live_quota      (offline, Codex is never started)

The bug: mid-call ChatGPT answered "You've hit your usage limit ... try again at 8:42 AM". The
call reopened ChatGPT Live over and over, showed the same red error twice, and never tried the
plan's second account or a different call path, even with Claude Max already chosen as the main
model. What this file holds in place:
  - that ChatGPT text counts as out of quota, and "try again at 8:42 AM" becomes the reset time;
  - a handshake failure is raised ONCE from start_webrtc with no extra error event, while a
    failure in the middle of a call is an error event with code "quota";
  - the websocket route rests the account the call used (the same store chat uses) and sends a
    "quota" frame;
  - one account resting means the call moves to the next ChatGPT account and its own CODEX_HOME;
  - every account resting means the path is no longer ChatGPT Live (api with a key, otherwise
    basic) and the detail says "quota";
  - each account gets its own Codex app-server, because the login sits in its CODEX_HOME.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

SANDBOX = Path(tempfile.mkdtemp(prefix='naota-live-quota-'))
os.environ.setdefault('NAOTA_STATE_DIR', str(SANDBOX / 'state'))
FAKE_HOME = SANDBOX / 'home'
(FAKE_HOME / '.codex').mkdir(parents=True, exist_ok=True)
for home_var in ('HOME', 'USERPROFILE'):
    os.environ[home_var] = str(FAKE_HOME)
os.environ.pop('CODEX_HOME', None)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import codex_realtime  # noqa: E402
import limit_learner  # noqa: E402
import model_routing  # noqa: E402
import plan_accounts  # noqa: E402
import voice_call  # noqa: E402
import voice_live  # noqa: E402

failed = []


def check(name, cond, extra=''):
    detail = f'  [{extra}]' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failed.append(name)


LIMIT_TEXT = (
    "You've hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro), visit "
    'https://chatgpt.com/settings/usage to purchase more credits or try again at 8:42 AM.'
)
PROVIDER = 'openai-oauth'
ONE_HOUR = 3600


def realtime_error(message):
    return {'method': 'thread/realtime/error', 'params': {'threadId': 'th-1', 'message': message}}


def rest_for_an_hour(account):
    model_routing.mark_rest(PROVIDER, account, until=time.time() + ONE_HOUR)


# ---- reading the limit text ----
def check_limit_parsing():
    now = time.time()
    parsed = limit_learner.parse_subscription_limit(LIMIT_TEXT, 'codex', now=now)
    check(
        'the ChatGPT usage-limit message counts as out of quota',
        parsed is not None and parsed.engine == 'codex',
    )
    check(
        "'try again at 8:42 AM' turns into a reset time",
        bool(parsed) and now < parsed.reset_epoch <= now + 86400,
        getattr(parsed, 'reset_epoch', None),
    )
    check(
        'the reset note keeps the 8:42 from the message',
        bool(parsed) and '8:42' in (parsed.reset_text or ''),
    )
    in_minutes = limit_learner.parse_subscription_limit(
        'usage limit reached, try again in 45 minutes', 'codex', now=now
    )
    check(
        "'try again in 45 minutes' is still read as a delay",
        abs(in_minutes.reset_epoch - (now + 2700)) < 1,
    )
    check(
        'an unrelated realtime error is not taken for a quota',
        voice_live.quota_error('thread does not support realtime conversation') is None,
    )


# ---- ChatGPTLive: one report on handshake, code quota mid-call ----
class StubAppServer:
    def __init__(self):
        self.queue = None

    async def request(self, method, params=None, timeout=30.0):
        if method == 'thread/start':
            return {'thread': {'id': 'th-1'}}
        return {}

    def subscribe(self, thread_id):
        self.queue = asyncio.Queue()
        return self.queue

    def unsubscribe(self, thread_id):
        pass


async def check_provider():
    requested = {}

    async def open_server(home=None):
        requested['home'] = home
        return StubAppServer()

    second = voice_live.ChatGPTLive(
        app_server_getter=open_server, account='acc2', codex_home='/x/acc2/codex'
    )
    await second.connect()
    check(
        'a call on the extra account opens the app-server for that CODEX_HOME',
        requested.get('home') == '/x/acc2/codex',
    )
    second._sdp = asyncio.get_running_loop().create_future()
    events = second.translate(realtime_error(LIMIT_TEXT))
    check('handshake failure: no extra error event, so a single red box', events == [], events)
    check(
        'handshake failure: start_webrtc gets the exception',
        second._sdp.done() and second._sdp.exception() is not None,
    )
    check('handshake failure: the provider records it as quota', second.quota is not None)

    default = voice_live.ChatGPTLive(app_server_getter=open_server)
    events = default.translate(realtime_error(LIMIT_TEXT))
    check(
        'a quota error during the call is tagged with code quota',
        len(events) == 1 and events[0].get('code') == 'quota',
        events,
    )
    check(
        'without arguments the provider sits on account 1',
        default.account == 'main' and default.codex_home == '',
    )
    events = default.translate(realtime_error('boom'))
    check(
        'any other error goes out without a code',
        len(events) == 1 and 'code' not in events[0],
        events,
    )
    await second.close()
    await default.close()


# ---- picking the account and the call path ----
def check_rotation():
    codex_realtime.realtime_available = lambda cfg: (True, '')
    single = {'model': {'openai_oauth': {'refresh_token': 'r'}}, 'voice': {}}
    model_routing.clear_rest(PROVIDER, plan_accounts.MAIN)
    check(
        'ChatGPT available: the call goes through ChatGPT Live',
        voice_call.select_call_engine(single)['engine'] == 'chatgpt',
    )

    rest_for_an_hour(plan_accounts.MAIN)
    picked = voice_call.select_call_engine(single)
    check(
        'a single account out of quota: ChatGPT Live is dropped, detail quota',
        picked['engine'] == 'basic' and picked['detail'] == 'quota',
        picked,
    )
    with_gemini = {
        'model': {'openai_oauth': {'refresh_token': 'r'}, 'gemini_api_key': 'g'},
        'voice': {},
    }
    picked = voice_call.select_call_engine(with_gemini)
    check(
        'a single account out of quota plus a Gemini key: Live runs on the key',
        picked['engine'] == 'api' and picked['live_provider'] == 'gemini',
        picked,
    )

    # Add a second signed-in ChatGPT account that keeps its login in its own folder.
    accounts = [{'id': 'main', 'enabled': True}, {'id': 'acc2', 'label': 'Work', 'enabled': True}]
    two_accounts = {
        'model': {'openai_oauth': {'refresh_token': 'r'}, 'accounts': {PROVIDER: accounts}},
        'voice': {},
    }
    folder = plan_accounts.home(PROVIDER, 'acc2')
    login = json.dumps({'tokens': {'refresh_token': 'r2'}})
    (folder / 'auth.json').write_text(login, encoding='utf-8')
    picked = voice_call.select_call_engine(two_accounts)
    check(
        'account 1 out but account 2 ready: the call stays on ChatGPT Live',
        picked['engine'] == 'chatgpt',
        picked,
    )
    chosen = voice_live._chatgpt_account(two_accounts)
    check(
        'the call uses account 2 and its own CODEX_HOME',
        chosen.get('account') == 'acc2' and chosen.get('codex_home') == str(folder),
        chosen,
    )
    live_cfg = dict(two_accounts, voice={'live_provider': 'chatgpt'})
    provider = voice_live._make_provider(live_cfg, '', 'vi-VN', '')
    check(
        'make_provider gives ChatGPT Live account 2',
        provider.account == 'acc2' and provider.codex_home == str(folder),
    )
    rest_for_an_hour('acc2')
    picked = voice_call.select_call_engine(two_accounts)
    check(
        'both accounts out: ChatGPT Live is not used',
        picked['engine'] != 'chatgpt' and picked['detail'] == 'quota',
        picked,
    )
    model_routing.clear_rest(PROVIDER, plan_accounts.MAIN)
    check(
        'account 1 recovered after its reset: the call goes back to account 1',
        voice_live._chatgpt_account(two_accounts) == {},
    )
    model_routing.clear_rest(PROVIDER, 'acc2')
    return single, folder


# ---- one Codex app-server per account ----
class StubProcess:
    """Answers each JSON-RPC request with an empty result, one line at a time."""

    def __init__(self, env):
        self.env = env
        self.stdin = self
        self.stdout = self

    def write(self, text):
        for line in text.splitlines():
            message = json.loads(line)
            if 'id' in message:
                self._reply = {'id': message['id'], 'result': {}}

    def flush(self):
        pass

    def readline(self):
        while not getattr(self, '_reply', None):
            time.sleep(0.01)
        reply, self._reply = self._reply, None
        return json.dumps(reply) + '\n'

    def poll(self):
        return None

    def kill(self):
        pass


started = []


def spawn_stub(argv, **kwargs):
    process = StubProcess(kwargs.get('env') or {})
    started.append(process)
    return process


async def check_app_servers(folder):
    codex_realtime._popen_factory = spawn_stub
    codex_realtime._find_cli = lambda: 'codex'
    codex_realtime._SERVER = None
    codex_realtime._EXTRA.clear()
    first = await codex_realtime.get_app_server()
    second = await codex_realtime.get_app_server(str(folder))
    check('account 2 has an app-server of its own', first is not second and len(started) == 2)
    second_home = started[1].env.get('CODEX_HOME')
    check(
        'the account 2 app-server is started with its CODEX_HOME',
        second_home == str(folder),
        second_home,
    )
    check(
        'the account 1 app-server stays on ~/.codex',
        started[0].env.get('CODEX_HOME') != str(folder),
    )
    again = await codex_realtime.get_app_server(str(folder))
    check('a running app-server is reused for the same account', again is second)


# ---- the Basic path's quick-reply brain ----
def check_quick_reply_brain(single):
    import voice_brain

    model_routing.clear_rest(PROVIDER, plan_accounts.MAIN)
    voice_brain._AUTO_CACHE['at'] = 0.0
    check(
        'ChatGPT available: the quick-reply brain is allowed to use it',
        voice_brain.plan_brain_available('codex', single),
    )
    voice_brain._rest_chatgpt_main({'raw': 'context_length_exceeded: too many tokens'})
    check(
        'running out of context rests no account',
        not model_routing.resting_until(PROVIDER, plan_accounts.MAIN),
    )
    voice_brain._rest_chatgpt_main({'content': LIMIT_TEXT})
    check(
        'hitting the plan limit rests account 1',
        model_routing.resting_until(PROVIDER, plan_accounts.MAIN) > time.time(),
    )
    check(
        'while account 1 rests the quick-reply brain leaves ChatGPT alone',
        not voice_brain.plan_brain_available('codex', single),
    )
    model_routing.clear_rest(PROVIDER, plan_accounts.MAIN)


# ---- the server route and the page ----
def read_text(path):
    return path.read_text(encoding='utf-8')


def check_route_and_page():
    main_src = read_text(SERVER / 'main.py')
    frame_part = main_src[
        main_src.index('def _voice_quota_frame') : main_src.index('async def voice_live_ws')
    ]
    check(
        'the route rests the account via _note_pin_limit, like chat does',
        '_note_pin_limit("codex"' in frame_part and 'account=' in frame_part,
    )
    route = main_src[main_src.index('async def voice_live_ws') :]
    route = route[: route.index('\n@app.')]
    check(
        'both handshake and mid-call quota reply with the quota frame',
        route.count('_voice_quota_frame(prov)') == 2,
    )
    check(
        'with no Live path left the route sends the page to the Basic path',
        '"code": "use_basic"' in route,
    )
    app_js = read_text(ROOT / 'dashboard' / 'app.js')
    check(
        'a quota frame makes the page switch path',
        "errCode === 'quota'" in app_js and 'switchCallRoute(' in app_js,
    )
    voice_js = read_text(ROOT / 'dashboard' / 'voice-live.js')
    check(
        'voice-live.js forwards the error code',
        "notify('onError', d.message || 'error', d.code || '')" in voice_js,
    )


check_limit_parsing()
asyncio.run(check_provider())
single_account_cfg, second_folder = check_rotation()
asyncio.run(check_app_servers(second_folder))
check_quick_reply_brain(single_account_cfg)
check_route_and_page()

if failed:
    print(f'\n{len(failed)} FAIL')
    sys.exit(1)
print('\nall ok')
