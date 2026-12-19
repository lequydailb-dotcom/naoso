"""Gateway cards (several addresses + keys each) and extra Antigravity accounts.

    python tests/run.py adv_keys_and_agy_accounts     (no network, no real `agy`)

Background:
1. For a while "Advanced API key" sat on the Anthropic-compatible route, and the "Claude
   Compatible" card disappeared. The owner wanted that card back, wanted the advanced keys on a
   route of their own in the OpenAI format (that format lists the seller's models, which NVIDIA
   Build could not do on the Claude route), and wanted several keys on BOTH cards ("OpenAI
   Compatible" and "Claude Compatible"). Each card now keeps a list of gateways. Older code still
   reads the single legacy fields (`<prefix>_base/_key/_models`), so the active gateway is copied
   into them; a gateway that runs out of quota rests while the next one serves.
2. Rotating Antigravity: an extra Google account runs `agy` with a HOME and file token storage of
   its own (Linux only).
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-adv-')

import config as cfgmod  # noqa: E402
import model_routing  # noqa: E402
import adv_keys  # noqa: E402
import plan_accounts  # noqa: E402
import main  # noqa: E402

CLAUDE_ROUTE = adv_keys.ANTHROPIC
OPENAI_ROUTE = adv_keys.OPENAI
KIMI_BASE = 'https://api.moonshot.ai/anthropic'
MINIMAX_BASE = 'https://api.minimax.io/anthropic'
NVIDIA_BASE = 'https://integrate.api.nvidia.com/v1'
LLAMA = 'meta/llama-3.3-70b-instruct'
problems = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        problems.append(label)


def labels(model_cfg, route):
    return [gateway['label'] for gateway in adv_keys.gateways(model_cfg, route)]


def legacy_single_gateway():
    """An older machine keeps one gateway in the flat fields; each card reads it as gateway 1."""
    old = {
        'anthropic_compat_base': KIMI_BASE + '/v1',
        'anthropic_compat_key': 'sk-old-1111',
        'anthropic_compat_models': ['kimi-k2'],
        'openai_compat_base': NVIDIA_BASE + '/chat/completions',
        'openai_compat_key': 'nvapi-9z',
        'catalog': {'openai-compat': [LLAMA]},
    }
    claude = adv_keys.gateways(old, CLAUDE_ROUTE)
    check(
        'legacy Claude Compatible gateway reads as gateway 1',
        len(claude) == 1
        and claude[0]['id'] == adv_keys.legacy_id(CLAUDE_ROUTE)
        and claude[0]['base'] == KIMI_BASE
        and claude[0]['key'] == 'sk-old-1111',
        claude,
    )
    check('its name is the host people recognise', claude[0]['label'] == 'api.moonshot.ai')
    openai = adv_keys.gateways(old, OPENAI_ROUTE)
    check(
        'legacy OpenAI gateway reads as gateway 1 of Advanced API key, chat URL trimmed, catalog kept',
        len(openai) == 1
        and openai[0]['id'] == adv_keys.legacy_id(OPENAI_ROUTE)
        and openai[0]['base'] == NVIDIA_BASE
        and openai[0]['key'] == 'nvapi-9z'
        and openai[0]['models'] == [LLAMA],
        openai,
    )


def adding_gateways(cfg):
    """A second gateway joins behind the first; keys go to the encrypted key store."""
    kimi = adv_keys.add(cfg, CLAUDE_ROUTE, 'Kimi', KIMI_BASE, 'sk-kimi-4c1e', ['kimi-k2'])
    minimax = adv_keys.add(
        cfg, CLAUDE_ROUTE, 'MiniMax', MINIMAX_BASE + '/v1/messages', 'sk-mm-90ab', ['MiniMax-M2']
    )
    check('two gateways, in the order added', labels(cfg, CLAUDE_ROUTE) == ['Kimi', 'MiniMax'])
    check(
        'keys live in account_keys, never in the list',
        'key' not in cfg['adv_keys'][0] and cfg['account_keys'][kimi['id']] == 'sk-kimi-4c1e',
    )
    check(
        'the address is normalised (/v1/messages dropped)',
        adv_keys.gateways(cfg, CLAUDE_ROUTE)[1]['base'] == MINIMAX_BASE,
    )
    check(
        'the first gateway is mirrored into the legacy fields',
        cfg['anthropic_compat_base'] == KIMI_BASE
        and cfg['anthropic_compat_key'] == 'sk-kimi-4c1e'
        and cfg['anthropic_compat_models'] == ['kimi-k2'],
    )
    page = adv_keys.view(cfg, CLAUDE_ROUTE)
    check(
        'the page sees the last 4 characters only',
        page[0]['key'] == '••••4c1e' and 'sk-kimi' not in str(page),
        page,
    )
    return kimi, minimax


def cards_stay_apart(cfg, kimi, minimax):
    """The Claude and OpenAI cards never share a gateway list or a key."""
    nvidia = adv_keys.add(cfg, OPENAI_ROUTE, 'NVIDIA', NVIDIA_BASE + '/', 'nvapi-1111', [LLAMA])
    adv_keys.add(cfg, OPENAI_ROUTE, 'Local', 'http://127.0.0.1:1234/v1', '', ['qwen3'])
    check(
        'OpenAI Compatible keeps its own list',
        labels(cfg, OPENAI_ROUTE) == ['NVIDIA', 'Local']
        and len(adv_keys.gateways(cfg, CLAUDE_ROUTE)) == 2
        and nvidia['id'].startswith('advo_'),
    )
    check(
        'OpenAI Compatible mirrors into the OpenAI fields only',
        cfg['openai_compat_base'] == NVIDIA_BASE
        and cfg['openai_compat_key'] == 'nvapi-1111'
        and cfg['anthropic_compat_key'] == 'sk-kimi-4c1e',
    )
    check(
        'a gateway with no key is allowed on the OpenAI route',
        adv_keys.gateways(cfg, OPENAI_ROUTE)[1]['key'] == '',
    )
    adv_keys.save_list(cfg, CLAUDE_ROUTE, [{'id': kimi['id']}, {'id': minimax['id']}])
    check(
        'saving the Claude list leaves the OpenAI keys alone',
        cfg['account_keys'].get(nvidia['id']) == 'nvapi-1111',
    )
    moved = adv_keys.rest_and_rotate(cfg, OPENAI_ROUTE, 'nvapi-1111', 600)
    check(
        'quota on NVIDIA moves OpenAI Compatible to the next gateway, even one with no key',
        moved
        and cfg['openai_compat_base'] == 'http://127.0.0.1:1234/v1'
        and cfg['openai_compat_key'] == '',
    )
    check(
        "a keyless gateway is found by the 'none' key the route sends",
        adv_keys.account_no(cfg, OPENAI_ROUTE, 'none') == (2, 'Local'),
    )
    model_routing.clear_rest(OPENAI_ROUTE, nvidia['id'])
    adv_keys.forget(cfg, OPENAI_ROUTE)
    check(
        'Disconnect on OpenAI Compatible forgets its gateways only',
        adv_keys.gateways(cfg, OPENAI_ROUTE) == []
        and not cfg['openai_compat_base']
        and nvidia['id'] not in cfg['account_keys']
        and len(adv_keys.gateways(cfg, CLAUDE_ROUTE)) == 2,
    )


def quota_rotation(cfg, kimi, minimax):
    """An exhausted gateway rests, the next takes over, and the card's model follows it."""
    model_routing.set_profile(cfg, CLAUDE_ROUTE, model='kimi-k2')
    moved = adv_keys.rest_and_rotate(cfg, CLAUDE_ROUTE, 'sk-kimi-4c1e', 600)
    check(
        'quota on Kimi switches to MiniMax',
        moved
        and cfg['anthropic_compat_key'] == 'sk-mm-90ab'
        and cfg['anthropic_compat_base'] == MINIMAX_BASE,
    )
    check(
        "the card's model moves to a model MiniMax lists",
        model_routing.profile(cfg, CLAUDE_ROUTE)['model'] == 'MiniMax-M2',
    )
    check(
        'the resting gateway shows until when',
        adv_keys.view(cfg, CLAUDE_ROUTE)[0]['resting_until'] > time.time(),
    )
    adv_keys.rest_and_rotate(cfg, CLAUDE_ROUTE, 'sk-mm-90ab', 600)
    check(
        'all gateways resting: no active gateway (the route is not ready)',
        adv_keys.active(cfg, CLAUDE_ROUTE) is None,
    )
    for gateway in (kimi, minimax):
        model_routing.clear_rest(CLAUDE_ROUTE, gateway['id'])


def page_list_edits(cfg, kimi, minimax):
    """What the settings page sends back: order, on/off, renames, removals, edits."""
    renamed_off = {'id': kimi['id'], 'enabled': False, 'label': 'Kimi cũ'}
    adv_keys.save_list(cfg, CLAUDE_ROUTE, [{'id': minimax['id']}, renamed_off])
    listed = adv_keys.gateways(cfg, CLAUDE_ROUTE)
    check(
        'reorder and switch off',
        [gateway['id'] for gateway in listed] == [minimax['id'], kimi['id']]
        and listed[1]['enabled'] is False
        and listed[1]['label'] == 'Kimi cũ',
    )
    check('the new first gateway is mirrored', cfg['anthropic_compat_key'] == 'sk-mm-90ab')
    adv_keys.save_list(cfg, CLAUDE_ROUTE, [{'id': minimax['id']}])
    check(
        'a gateway missing from a stale page is kept',
        len(adv_keys.gateways(cfg, CLAUDE_ROUTE)) == 2,
    )
    adv_keys.save_list(cfg, CLAUDE_ROUTE, [{'id': minimax['id']}], removed=[kimi['id']])
    check(
        'a removed gateway goes with its key',
        len(adv_keys.gateways(cfg, CLAUDE_ROUTE)) == 1 and kimi['id'] not in cfg['account_keys'],
    )
    moved = adv_keys.add(
        cfg, CLAUDE_ROUTE, 'Moved', 'https://old.example.com/anthropic', 'sk-old-7777', ['x']
    )
    adv_keys.update(
        cfg, CLAUDE_ROUTE, moved['id'], base='https://new.example.com/anthropic', key=''
    )
    after_move = next(
        gateway for gateway in adv_keys.gateways(cfg, CLAUDE_ROUTE) if gateway['id'] == moved['id']
    )
    check(
        'a new address with no key typed drops the old key (never sent to the new host)',
        after_move['key'] == '' and moved['id'] not in cfg['account_keys'],
    )
    adv_keys.save_list(cfg, CLAUDE_ROUTE, [], removed=[moved['id']])
    check(
        'edit keeps the key when none is typed',
        adv_keys.update(
            cfg, CLAUDE_ROUTE, minimax['id'], label='MM', base=None, key='', models=None
        )
        and adv_keys.gateways(cfg, CLAUDE_ROUTE)[0]['key'] == 'sk-mm-90ab'
        and adv_keys.gateways(cfg, CLAUDE_ROUTE)[0]['label'] == 'MM',
    )


def seed_saved_settings():
    seeds = (
        (CLAUDE_ROUTE, 'Kimi', KIMI_BASE, 'sk-kimi-4c1e', ['kimi-k2']),
        (CLAUDE_ROUTE, 'MiniMax', MINIMAX_BASE, 'sk-mm-90ab', ['MiniMax-M2']),
        (OPENAI_ROUTE, 'NVIDIA', NVIDIA_BASE, 'nvapi-2222', [LLAMA]),
    )
    with cfgmod._SETTINGS_LOCK:
        settings = cfgmod.read_settings()
        for route, label, base, key, models in seeds:
            adv_keys.add(settings['model'], route, label, base, key, models)
        cfgmod.write_settings(settings)


def server_wiring(main_source):
    """Card names, route readiness and quota rotation written back to disk."""
    seed_saved_settings()
    saved_model = cfgmod.read_settings()['model']
    cards = {card['id']: card for card in main._providers_view(cfgmod.read_settings())}
    claude_card, openai_card = cards[CLAUDE_ROUTE], cards[OPENAI_ROUTE]
    check(
        'the Anthropic route is its own card again, named Claude Compatible',
        claude_card['configured'] is True and claude_card['label'] == 'Claude Compatible',
        claude_card['label'],
    )
    check(
        'the OpenAI route keeps its card, OpenAI Compatible, now with several keys',
        openai_card['configured'] is True and openai_card['label'] == 'OpenAI Compatible',
        openai_card['label'],
    )
    check(
        'route ready while a gateway can run',
        main._route_ready(saved_model, CLAUDE_ROUTE) is True
        and main._route_ready(saved_model, OPENAI_ROUTE) is True,
    )
    main._note_api_limit(saved_model, CLAUDE_ROUTE, 'sk-kimi-4c1e', '429 rate limit', 600)
    check(
        'a quota error in chat moves the saved route to the next gateway',
        cfgmod.read_settings()['model']['anthropic_compat_key'] == 'sk-mm-90ab',
    )
    fallback = main._chat_next_route(saved_model, CLAUDE_ROUTE, 'sk-kimi-4c1e', [])
    check(
        'the same turn reruns on the next gateway before the next card',
        fallback.get('route', ('',))[0] == CLAUDE_ROUTE and fallback['route'][2] == 'sk-mm-90ab',
        fallback,
    )
    check(
        'the settings page never receives gateway keys',
        'shown_model.pop(adv_keys.field(gateway_kind), None)' in main_source
        and 'shown_model.pop("account_keys", None)' in main_source,
    )
    check(
        'Disconnect forgets every gateway of the card',
        'adv_keys.forget(mcfg, target)' in main_source,
    )


class FakeRequest:
    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return self.payload


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self.payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self.payload


SELLER_MODELS = {
    'object': 'list',
    'data': [
        {'id': 'nvidia/llama-3.1-nemotron-70b-instruct'},
        {'id': 'deepseek-ai/deepseek-r1'},
    ],
}
http_log = []


class FakeAsyncClient:
    """Stands in for httpx.AsyncClient: a seller with 'nolist' in its URL has no /models."""

    def __init__(self, *_args, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def get(self, url, headers=None):
        http_log.append(('GET', url, (headers or {}).get('Authorization')))
        if 'nolist' in url:
            return FakeResponse(404, {'error': 'no'})
        return FakeResponse(200, SELLER_MODELS)

    async def post(self, url, headers=None, json=None):
        http_log.append(('POST', url, (json or {}).get('model')))
        return FakeResponse(200, {'choices': []})


def connect(payload):
    return asyncio.run(main.openai_compat_connect(FakeRequest(payload)))


def openai_compat_connect_flow():
    """OpenAI Compatible connects a seller and reads its model list."""
    import httpx

    with mock.patch.object(httpx, 'AsyncClient', FakeAsyncClient):
        reply = connect(
            {'base': NVIDIA_BASE, 'key': 'nvapi-new', 'label': 'NVIDIA Build', 'add': True}
        )
        check(
            'NVIDIA Build connects and its models are listed',
            reply.get('ok') and reply.get('models') == 2 and reply.get('listed'),
            reply,
        )
        check(
            'the list is read from {base}/models with a Bearer key',
            http_log[0] == ('GET', NVIDIA_BASE + '/models', 'Bearer nvapi-new'),
            http_log,
        )
        saved = [
            gateway
            for gateway in adv_keys.gateways(cfgmod.read_settings()['model'], OPENAI_ROUTE)
            if gateway['label'] == 'NVIDIA Build'
        ]
        check(
            "the gateway is saved on OpenAI Compatible with the seller's models",
            len(saved) == 1
            and 'deepseek-ai/deepseek-r1' in saved[0]['models']
            and saved[0]['key'] == 'nvapi-new',
            saved,
        )
        no_list = {'base': 'https://nolist.example.com/v1', 'key': 'k', 'add': True}
        reply = connect(no_list)
        check(
            'a seller with no list opens the model box instead of failing',
            reply.get('need_models') is True and not reply.get('ok'),
            reply,
        )
        reply = connect({**no_list, 'models': 'my-model'})
        check(
            'with a typed model it checks one tiny chat call and saves',
            reply.get('ok')
            and http_log[-1]
            == ('POST', 'https://nolist.example.com/v1/chat/completions', 'my-model'),
            (reply, http_log[-1:]),
        )


class EngineStub:
    """Bare object that plan_accounts.use() can set agy_home on."""


def antigravity_accounts(main_source):
    agy = 'antigravity-cli'
    on_linux = sys.platform.startswith('linux')
    check(
        'Antigravity can hold extra accounts on Linux only',
        plan_accounts.available(agy) == on_linux,
    )
    if on_linux:
        home = plan_accounts.home(agy, 'acc_agy1')
        env = plan_accounts.env_for(agy, home)
        check(
            'an extra account runs agy with its own HOME and file storage',
            env == {'HOME': str(home), 'GEMINI_FORCE_FILE_STORAGE': 'true'},
            env,
        )
        check(
            'not signed in before agy writes its token',
            plan_accounts.signed_in(agy, 'acc_agy1') is False,
        )
        token_file = home / '.gemini' / 'antigravity-cli' / 'antigravity-oauth-token'
        token_file.parent.mkdir(parents=True, exist_ok=True)
        token_file.write_text('x')
        check(
            'signed in once the token file exists',
            plan_accounts.signed_in(agy, 'acc_agy1') is True,
        )
        engine = EngineStub()
        plan_accounts.use(engine, agy, 'acc_agy1')
        check(
            "the engine is pointed at the account's HOME",
            getattr(engine, 'agy_home', None) == str(home),
        )
        plan_accounts.use(engine, agy, plan_accounts.MAIN)
        check("account 1 keeps the machine's own login", engine.agy_home is None)
    agy_source = (Path(SERVER) / 'antigravity_cli.py').read_text(encoding='utf-8')
    needles = (
        "getattr(self, 'agy_home', None)",
        "'HOME': account_home",
        "'GEMINI_FORCE_FILE_STORAGE': 'true'",
        'def engine_env(self)',
    )
    check(
        'the agy process gets HOME and file storage for an extra account',
        all(needle in agy_source for needle in needles)
        and agy_source.count('self.engine_env()') >= 1,
    )
    check(
        'the chat turn picks the Antigravity account to run',
        't.accounts["antigravity-cli"] = _plan_account_apply(agy, "antigravity-cli", t.mcfg)'
        in main_source,
    )


legacy_single_gateway()
shared_cfg = {}
kimi_gw, minimax_gw = adding_gateways(shared_cfg)
cards_stay_apart(shared_cfg, kimi_gw, minimax_gw)
quota_rotation(shared_cfg, kimi_gw, minimax_gw)
page_list_edits(shared_cfg, kimi_gw, minimax_gw)
MAIN_SOURCE = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
server_wiring(MAIN_SOURCE)
openai_compat_connect_flow()
antigravity_accounts(MAIN_SOURCE)

print()
if problems:
    print(f'ĐỎ {len(problems)} mục')
    raise SystemExit(1)
print('Tất cả xanh.')
