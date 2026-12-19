"""Voice input on the ChatGPT plan, with the ear chosen by the main brain's vendor.

    python tests/run.py chatgpt_ear      (offline: HTTP and the sign-in are faked)

The request came in two steps: "if the subscription has a Whisper, use it", then "no setting; it
sorts itself out from the main model: on ChatGPT use that plan's Whisper, and the same for Claude,
Antigravity and Grok". Of those four plans only ChatGPT gives Naota an ear (the dictation endpoint
of the ChatGPT and Codex desktop apps, on the sign-in Naota already holds). Pinned here:
  - the ChatGPT ear is there as soon as ChatGPT is connected on the Models page, with no key;
  - "auto" puts the main brain's own vendor first (ChatGPT plan, Groq, OpenAI), then Groq,
    ChatGPT, OpenAI;
  - Claude, Antigravity and Grok brains get the best ear the machine has;
  - an ear that fails passes the sentence to the next one, silence does not;
  - what the ChatGPT ear sends: endpoint, bearer, account id, file, language;
  - voice messages (Telegram, Zalo) use the same order and the ChatGPT sign-in;
  - an agent hears with its own model's vendor: a dedicated bot, a partner's chat, a chat pinned
    to a model.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-gpt-ear-'))

import main  # noqa: E402
import stt  # noqa: E402
import voice_ear  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')
failures = []


def check(name, cond, more=''):
    shown = ('  [' + str(more) + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


def wait(coroutine):
    return asyncio.run(coroutine)


CHATGPT_LOGIN = {
    'openai_oauth': {'access_token': 'tok', 'refresh_token': 'rt', 'account_id': 'acct_1'}
}
GROQ_KEY = {'groq_api_key': 'gsk_test'}
OPENAI_KEY = {'openai_api_key': 'sk-test'}


def settings(*model_parts, **voice):
    model = {}
    for part in model_parts:
        model.update(part)
    return {'model': model, 'voice': dict(voice)}


# --- 1. choosing: the ear follows the main brain
check(
    'ChatGPT connected -> the ChatGPT ear is available with no key',
    voice_ear.availability(settings(CHATGPT_LOGIN))['chatgpt'] is True,
)
check(
    'only a refresh token (access expired) still counts as connected',
    voice_ear.availability(settings({'openai_oauth': {'refresh_token': 'rt'}}))['chatgpt'] is True,
)
check(
    'ChatGPT not connected -> no ChatGPT ear',
    voice_ear.availability(settings(GROQ_KEY))['chatgpt'] is False,
)

pick = voice_ear.select_ear(settings(CHATGPT_LOGIN, GROQ_KEY, OPENAI_KEY), 'openai-oauth')
check(
    'ChatGPT brain -> ChatGPT plan ear first, same vendor',
    (pick['provider'], pick['kind'], pick['reason'])
    == ('chatgpt', 'upload', voice_ear.REASON_SAME_VENDOR),
    pick,
)
check(
    '... with the other ears behind it, best first',
    pick['fallbacks'] == ['groq', 'openai'],
    pick['fallbacks'],
)

pick = voice_ear.select_ear(settings(CHATGPT_LOGIN, GROQ_KEY), 'groq')
check(
    'Groq brain -> Groq ear first, ChatGPT plan behind',
    pick['provider'] == 'groq' and pick['fallbacks'] == ['chatgpt'],
    pick,
)

for brain in ('anthropic-cli', 'antigravity-cli', 'grok-cli'):
    pick = voice_ear.select_ear(settings(CHATGPT_LOGIN), brain)
    check(
        f'{brain} brain, ChatGPT connected only -> ChatGPT plan ear (no ear on that plan)',
        pick['provider'] == 'chatgpt' and pick['reason'] == voice_ear.REASON_BEST,
        pick,
    )
    pick = voice_ear.select_ear(settings(CHATGPT_LOGIN, GROQ_KEY, OPENAI_KEY), brain)
    check(
        f'{brain} brain with every ear -> Groq, then ChatGPT plan, then the paid OpenAI key',
        pick['provider'] == 'groq' and pick['fallbacks'] == ['chatgpt', 'openai'],
        pick,
    )

pick = voice_ear.select_ear(settings(CHATGPT_LOGIN, OPENAI_KEY), 'anthropic-cli')
check(
    'the plan the owner already pays for goes before the OpenAI key',
    pick['provider'] == 'chatgpt',
    pick,
)

pick = voice_ear.select_ear(settings(GROQ_KEY, ear='chatgpt'), 'openai-oauth')
check(
    'ChatGPT chosen by hand but not connected -> no ear, reason chosen_unavailable',
    pick['provider'] == '' and pick['reason'] == voice_ear.REASON_CHOSEN_UNAVAILABLE,
    pick,
)
pick = voice_ear.select_ear(settings(CHATGPT_LOGIN, GROQ_KEY, ear='chatgpt'), 'anthropic-cli')
check(
    'ChatGPT chosen by hand -> ChatGPT, the rest stay as fallbacks',
    (pick['provider'], pick['reason'], pick['fallbacks'])
    == ('chatgpt', voice_ear.REASON_CHOSEN, ['groq']),
    pick,
)
pick = voice_ear.select_ear(settings(CHATGPT_LOGIN, ear='off'), 'openai-oauth')
check(
    'off still wins over the plan',
    pick['provider'] == '' and pick['reason'] == voice_ear.REASON_OFF,
)
check(
    'voice messages pass choice=auto, so off on the mic does not silence them',
    voice_ear.order(settings(CHATGPT_LOGIN, ear='off'), 'openai-oauth', 'auto') == ['chatgpt'],
)
check("'chatgpt' is a value the settings route accepts", 'chatgpt' in voice_ear.CHOICES)

# --- 2. what the ChatGPT ear sends
outgoing = []
canned = {'status': 200, 'json': {'text': 'Mở Claude Code giúp anh nhé'}}


class CannedResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self.payload = payload

    def json(self):
        return self.payload


class RecordingHttpClient:
    """Stands in for httpx.AsyncClient: keeps each POST and answers from `canned`."""

    def __init__(self, *_args, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def post(self, url, headers=None, data=None, files=None, json=None):
        outgoing.append(
            {'url': url, 'headers': headers or {}, 'data': data or {}, 'files': files or {}}
        )
        return CannedResponse(canned['status'], canned['json'])


real_http_client = stt.httpx.AsyncClient
stt.httpx.AsyncClient = RecordingHttpClient
try:
    webm_clip = b'\x1aE\xdf\xa3' + b'\x00' * 64
    heard = wait(stt.chatgpt_nghe(webm_clip, 'voice.webm', 'tok', 'acct_1', ''))
    request = outgoing[-1]
    check(
        'ChatGPT ear: hears and returns the text',
        heard.get('ok') and heard.get('text') == 'Mở Claude Code giúp anh nhé',
        heard,
    )
    check(
        "... on the plan's dictation endpoint",
        request['url'] == stt.CHATGPT_STT_URL == 'https://chatgpt.com/backend-api/transcribe',
    )
    check(
        "... with the plan's bearer token and account id",
        request['headers'].get('Authorization') == 'Bearer tok'
        and request['headers'].get('ChatGPT-Account-Id') == 'acct_1',
    )
    upload = request['files'].get('file') or ()
    check(
        '... the audio as the multipart file, named and typed as webm',
        upload[0] == 'voice.webm' and upload[1] == webm_clip and upload[2] == 'audio/webm',
        upload[:1] + upload[2:],
    )
    check(
        '... no language hint when the mic is on Multilingual (the model detects it)',
        'language' not in request['data'],
    )
    check('... no prompt field: the endpoint takes none', 'prompt' not in request['data'])

    wait(stt.chatgpt_nghe(webm_clip, 'voice.webm', 'tok', '', 'vi'))
    check("language hint 'vi' is passed on", outgoing[-1]['data'].get('language') == 'vi')
    check('no account id -> header left out', 'ChatGPT-Account-Id' not in outgoing[-1]['headers'])

    wait(stt.chatgpt_nghe(b'OggS' + b'\x00' * 64, 'voice.oga', 'tok', 'acct_1', None))
    upload = outgoing[-1]['files']['file']
    check(
        "a Telegram .oga goes as ogg, default language 'vi' as for every ear",
        upload[2] == 'audio/ogg' and outgoing[-1]['data'].get('language') == 'vi',
        (upload[0], upload[2], outgoing[-1]['data']),
    )

    requests_so_far = len(outgoing)
    heard = wait(stt.chatgpt_nghe(webm_clip, 'voice.webm', '', '', ''))
    check(
        'no login -> thieu_key, nothing sent',
        heard.get('ly_do') == 'thieu_key' and len(outgoing) == requests_so_far,
    )

    canned.update(status=401, json={'detail': 'Unauthorized'})
    heard = wait(stt.chatgpt_nghe(webm_clip, 'voice.webm', 'tok', 'acct_1', ''))
    check(
        'vendor refuses -> loi (the next ear takes over)',
        heard.get('ly_do') == 'loi' and not heard.get('ok'),
        heard,
    )

    canned.update(
        status=200,
        json={'text': 'Hãy subscribe cho kênh Ghiền Mì Gõ để không bỏ lỡ những video hấp dẫn'},
    )
    heard = wait(stt.chatgpt_nghe(webm_clip, 'voice.webm', 'tok', 'acct_1', ''))
    check(
        'a made-up YouTube outro is cut like for every ear -> khong_nghe_ro',
        heard.get('ly_do') == 'khong_nghe_ro',
        heard,
    )
finally:
    stt.httpx.AsyncClient = real_http_client

# --- 3. a failing ear hands the sentence on; silence does not
ear_calls = []
ear_answers = {}


def stand_in_ear(name):
    async def ear(*_args, **_kwargs):
        ear_calls.append(name)
        return ear_answers.get(name) or {'ok': True, 'text': f'nghe bằng {name}', 'model': name}

    return ear


real_ears = (
    stt.groq_nghe,
    stt.openai_nghe,
    stt.chatgpt_nghe,
    stt.gemini_nghe,
    voice_ear.chatgpt_creds,
)
stt.groq_nghe = stand_in_ear('groq')
stt.openai_nghe = stand_in_ear('openai')
stt.chatgpt_nghe = stand_in_ear('chatgpt')
stt.gemini_nghe = stand_in_ear('gemini')


async def signed_in_creds():
    return {'access_token': 'tok', 'account_id': 'acct_1'}


voice_ear.chatgpt_creds = signed_in_creds
CLIP = ('v.webm', b'\x1aE\xdf\xa3', 'audio/webm')


def dictate(session=None):
    data = {'lang': 'auto'}
    if session is not None:
        data['session'] = session
    return client.post('/stt', files={'file': CLIP}, data=data)


def fresh_calls():
    ear_calls.clear()


try:
    every_key = {'groq': 'g', 'openai': 'o', 'gemini': 'm', 'chatgpt': {'access_token': 'tok'}}
    fresh_calls()
    heard = wait(stt.listen_any(b'x', 'a.ogg', every_key, order=['chatgpt']))
    check(
        'voice message: the order given puts the ChatGPT plan first',
        ear_calls == ['chatgpt'] and heard['ear'] == 'chatgpt',
    )
    fresh_calls()
    wait(stt.listen_any(b'x', 'a.ogg', {'groq': 'g', 'chatgpt': {'access_token': 'tok'}}))
    check('no order given: Groq first, as before', ear_calls == ['groq'])
    fresh_calls()
    ear_answers['chatgpt'] = {'ok': False, 'ly_do': 'loi', 'noi_voi_naota': 'x'}
    heard = wait(stt.listen_any(b'x', 'a.ogg', every_key, order=['chatgpt']))
    check(
        'ChatGPT ear down -> the next ear hears the voice message',
        ear_calls == ['chatgpt', 'groq'] and heard['ear'] == 'groq',
        ear_calls,
    )
    fresh_calls()
    wait(stt.listen_any(b'x', 'a.ogg', {'groq': 'g', 'chatgpt': {}}, order=['chatgpt']))
    check('ChatGPT not connected -> skipped, no call', ear_calls == ['groq'], ear_calls)

    def mic_upload():
        return wait(
            voice_ear.transcribe_upload(
                settings(CHATGPT_LOGIN, GROQ_KEY),
                b'x',
                'v.webm',
                'auto',
                '',
                provider='chatgpt',
                fallbacks=['groq'],
            )
        )

    fresh_calls()
    heard = mic_upload()
    check(
        'dashboard mic: ChatGPT ear down -> Groq hears the sentence',
        ear_calls == ['chatgpt', 'groq'] and heard['ok'] and heard['text'] == 'nghe bằng groq',
        (ear_calls, heard),
    )
    fresh_calls()
    ear_answers['chatgpt'] = {'ok': False, 'ly_do': 'khong_nghe_ro', 'noi_voi_naota': 'x'}
    heard = mic_upload()
    check(
        'silence is silence: no second ear, the browser keeps its text',
        ear_calls == ['chatgpt'] and not heard['ok'],
        (ear_calls, heard),
    )
    ear_answers.clear()

    # the routes
    real_read_settings = main.cfgmod.read_settings
    try:
        main.cfgmod.read_settings = lambda: dict(
            settings(CHATGPT_LOGIN, GROQ_KEY),
            model=dict(CHATGPT_LOGIN, **GROQ_KEY, main={'provider': 'openai-oauth', 'model': ''}),
        )
        ear_info = client.get('/voice/ear').json()
        check(
            '/voice/ear: ChatGPT main brain -> ChatGPT plan ear, upload',
            ear_info['provider'] == 'chatgpt' and ear_info['kind'] == 'upload',
            ear_info,
        )
        fresh_calls()
        reply = dictate()
        check(
            '/stt: the ChatGPT plan hears the dictation',
            reply.json()['ok'] and ear_calls == ['chatgpt'],
            (ear_calls, reply.json()),
        )
        fresh_calls()
        heard = wait(main._stt_nghe(b'OggS', 'voice.oga'))
        check(
            'Telegram/Zalo voice message on a ChatGPT brain: the plan hears it first',
            heard.get('ok') and ear_calls[:1] == ['chatgpt'] and heard.get('ear') == 'chatgpt',
            (ear_calls, heard),
        )

        main.cfgmod.read_settings = lambda: {
            'model': dict(CHATGPT_LOGIN, **GROQ_KEY, main={'provider': 'anthropic-cli'}),
            'voice': {'ear': 'off'},
        }
        fresh_calls()
        wait(main._stt_nghe(b'OggS', 'voice.oga'))
        check(
            'voice message, Claude brain, mic ear off -> still heard, Groq first',
            ear_calls[:1] == ['groq'],
            ear_calls,
        )
    finally:
        main.cfgmod.read_settings = real_read_settings

    # --- 4. agents hear with their own model's vendor, not the main model's
    AGENT_MODELS = {'seller': {'provider': 'openai-oauth', 'model': 'gpt-5.1'}, 'writer': {}}
    real_hooks = (main.cfgmod.read_settings, main._model_cua_agent, main.get_store)
    main._model_cua_agent = lambda _brain, slug: dict(AGENT_MODELS.get(slug) or {})
    sessions = {}

    class SessionLookup:
        def get_session(self, sid):
            return sessions.get(sid)

    main.get_store = SessionLookup
    try:
        groq_main = {
            'model': dict(CHATGPT_LOGIN, **GROQ_KEY, main={'provider': 'groq'}),
            'voice': {},
        }
        main.cfgmod.read_settings = lambda: groq_main
        SELLER = {'brain': 'brain', 'slug': 'seller'}
        check(
            "agent on a ChatGPT model -> its ear is the ChatGPT plan's, the main brain is Groq",
            main._ear_brain_provider(groq_main, agent=SELLER) == 'openai-oauth',
        )
        check(
            "agent left on Default -> the main model's ear",
            main._ear_brain_provider(groq_main, agent={'brain': 'brain', 'slug': 'writer'})
            == 'groq',
        )
        check(
            "no agent, no chat -> the main model's ear",
            main._ear_brain_provider(groq_main) == 'groq',
        )

        fresh_calls()
        wait(main._stt_nghe(b'OggS', 'voice.oga', agent=SELLER))
        check(
            'voice message to a ChatGPT agent (dedicated bot) -> ChatGPT plan first, not the main Groq',
            ear_calls[:1] == ['chatgpt'],
            ear_calls,
        )
        fresh_calls()
        wait(main._stt_nghe(b'OggS', 'voice.oga'))
        check(
            "the same voice message to Naota itself -> Groq, the main model's vendor",
            ear_calls[:1] == ['groq'],
            ear_calls,
        )

        sessions['s-agent'] = {'channel': 'agent:seller', 'brain': 'brain'}
        sessions['s-pinned'] = {
            'channel': 'web',
            'pinned_provider': 'groq',
            'pinned_model': 'llama',
        }
        sessions['s-plain'] = {'channel': 'web'}
        fresh_calls()
        reply = dictate('s-agent')
        check(
            "dictating in a partner's chat (agent on ChatGPT) -> the ChatGPT plan hears it",
            reply.json()['ok'] and ear_calls == ['chatgpt'],
            (ear_calls, reply.json()),
        )
        fresh_calls()
        dictate('s-plain')
        check(
            "dictating in a normal chat -> the main model's vendor (Groq)",
            ear_calls == ['groq'],
            ear_calls,
        )
        fresh_calls()
        dictate('nope')
        check(
            "an unknown session id -> the main model's ear, no error",
            ear_calls == ['groq'],
            ear_calls,
        )

        chatgpt_main = {
            'model': dict(CHATGPT_LOGIN, **GROQ_KEY, main={'provider': 'openai-oauth'}),
            'voice': {},
        }
        main.cfgmod.read_settings = lambda: chatgpt_main
        fresh_calls()
        dictate('s-pinned')
        check(
            'a chat pinned to Groq on a ChatGPT machine -> Groq hears it (the model that answers)',
            ear_calls == ['groq'],
            ear_calls,
        )

        # the dedicated bot tells the ear which agent it is hearing for
        import chatbot_runtime

        received = {}

        async def ear_taking_agent(data, name, agent=None):
            received['agent'] = agent
            return {'ok': True, 'text': 'x'}

        async def ear_without_agent(data, name):
            received['plain'] = True
            return {'ok': True, 'text': 'x'}

        real_transcribe = chatbot_runtime._deps.get('transcribe')
        BOT_WITH_AGENT = {'agent': {'brain': 'b', 'slug': 'seller'}}
        try:
            chatbot_runtime._deps['transcribe'] = ear_taking_agent
            wait(chatbot_runtime._hear_for(BOT_WITH_AGENT)(b'x', 'v.m4a'))
            check(
                'dedicated bot: the ear is told which agent it hears for',
                received.get('agent') == {'brain': 'b', 'slug': 'seller'},
            )
            check(
                'bot without an agent: the ear unchanged',
                chatbot_runtime._hear_for({}) is ear_taking_agent,
            )
            chatbot_runtime._deps['transcribe'] = ear_without_agent
            wait(chatbot_runtime._hear_for(BOT_WITH_AGENT)(b'x', 'v.m4a'))
            check('an ear that takes no agent still works', received.get('plain') is True)
        finally:
            chatbot_runtime._deps['transcribe'] = real_transcribe
    finally:
        main.cfgmod.read_settings, main._model_cua_agent, main.get_store = real_hooks
finally:
    stt.groq_nghe, stt.openai_nghe, stt.chatgpt_nghe, stt.gemini_nghe, voice_ear.chatgpt_creds = (
        real_ears
    )

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - chatgpt_ear')
