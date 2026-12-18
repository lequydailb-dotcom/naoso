"""The two gateway cards (OpenAI Compatible, Claude Compatible) always offer something to pick.

    python tests/run.py compat_model_list     (a fake gateway on 127.0.0.1, no outside network)

On 13/11/2026 a user's picker showed "Could not load the model list" under OpenAI Compatible, with
no reason and no way forward. Running both cards against fake gateways turned up the following,
each pinned below:

1. A gateway answering its list in a different envelope (a bare list, {"models": [...]}, rows
   identified by "name") connected fine but then read as "no list".
2. A Base URL typed without /v1 never found the list at {base}/v1/models, and a machine that saved
   such an address before Naota validated addresses kept an empty picker forever.
3. A model name typed by the owner disappeared from the picker once the gateway listed others.
4. The reason shown was a raw exception, or a sentence still holding the "{base}" placeholder.
5. Remembering a list wrote back settings read BEFORE the gateway was asked, undoing a key saved
   in the meantime.
6. A gateway whose website answers every path with a page (HTTP 200) passed the connect check
   with a wrong address.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-compat-list-')
os.environ['NO_PROXY'] = os.environ['no_proxy'] = '127.0.0.1,localhost'

import config as cfgmod  # noqa: E402
import adv_keys  # noqa: E402
import main  # noqa: E402

fails = []
OA, AC = adv_keys.OPENAI, adv_keys.ANTHROPIC


def check(label, passed, extra=''):
    detail = f'  [{extra}]' if extra != '' and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + detail)
    if not passed:
        fails.append(label)


# A fake gateway. Each port has one behaviour; every path it is asked for is recorded.
BEHAVIOUR = {}
REQUESTED = {}
WEB_PAGE = b'<!doctype html><html>dashboard</html>'
MODEL_LISTS = {
    'openai': {'object': 'list', 'data': [{'id': 'zeta'}, {'id': 'alpha'}]},
    'bare': [{'id': 'm-a'}, {'id': 'm-b'}],
    'named': {'models': [{'name': 'models/g-1'}, {'name': 'g-2'}, 'g-3']},
    'site': {'data': [{'id': 'site-1'}]},
}
# Modes where the seller's website answers every other path with an HTML page.
WEBSITE_MODES = ('site', 'site_only')


class FakeGateway(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, status, body, content_type='application/json'):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header('content-type', content_type)
        self.send_header('content-length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def behaviour(self, logged_path):
        port = self.server.server_port
        REQUESTED.setdefault(port, []).append(logged_path)
        return BEHAVIOUR[port]

    def do_GET(self):
        mode = self.behaviour(self.path)
        if self.path == '/v1/models':
            if mode == 'refuses_key':
                return self.reply(401, {'error': 'bad key'})
            if mode in MODEL_LISTS:
                return self.reply(200, MODEL_LISTS[mode])
        if mode in WEBSITE_MODES:
            return self.reply(200, WEB_PAGE, 'text/html')
        return self.reply(404, {'error': 'not found'})

    def do_POST(self):
        self.rfile.read(int(self.headers.get('content-length') or 0))
        mode = self.behaviour('POST ' + self.path)
        if mode in WEBSITE_MODES and not self.path.startswith('/v1/'):
            return self.reply(200, WEB_PAGE, 'text/html')
        if self.path.endswith(('/chat/completions', '/messages')):
            return self.reply(200, {'choices': [{'message': {'content': 'x'}}], 'content': []})
        return self.reply(404, {'error': 'not found'})


def start_gateway(mode):
    server = ThreadingHTTPServer(('127.0.0.1', 0), FakeGateway)
    BEHAVIOUR[server.server_port] = mode
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f'http://127.0.0.1:{server.server_port}'


def port_of(base):
    return int(base.rsplit(':', 1)[1].split('/')[0])


class JsonRequest:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


def connect_openai(**body):
    return main.openai_compat_connect(JsonRequest(body))


def connect_anthropic(**body):
    return main.anthropic_compat_connect(JsonRequest(body))


def forget_gateways():
    settings = cfgmod.read_settings()
    model_settings = settings['model']
    for provider in adv_keys.PROVIDERS:
        adv_keys.forget(model_settings, provider)
        model_settings.get('catalog', {}).pop(provider, None)
    cfgmod.write_settings(settings)
    main._PROV_MODELS_CACHE.clear()


def model():
    return cfgmod.read_settings()['model']


def save_legacy_gateway(field_prefix, base, key):
    """Write the old base/key fields directly, as machines did before addresses were checked."""
    settings = cfgmod.read_settings()
    settings['model'][field_prefix + '_base'] = base
    settings['model'][field_prefix + '_key'] = key
    cfgmod.write_settings(settings)


async def listed(provider):
    main._PROV_MODELS_CACHE.clear()
    return await main.provider_models_index(provider)


# 1. Every envelope a seller might answer with is understood.
check(
    'OpenAI envelope {data: [{id}]}',
    main._model_ids({'data': [{'id': 'a'}, {'id': 'b'}]}) == ['a', 'b'],
)
check('a bare list of rows', main._model_ids([{'id': 'a'}, {'id': 'b'}]) == ['a', 'b'])
check(
    "{models: [...]} with rows named by `name`, Google's models/ prefix cut, plain strings",
    main._model_ids(MODEL_LISTS['named']) == ['g-1', 'g-2', 'g-3'],
)
check(
    'no duplicates, empty rows dropped',
    main._model_ids({'data': [{'id': 'a'}, {'id': 'a'}, {}, None, {'id': ''}]}) == ['a'],
)
check(
    'a reply that is no list reads as no models',
    main._model_ids({'error': 'x'}) == [] and main._model_ids('<html>') == [],
)


def list_urls(base):
    return [url for url, _ in main._openai_list_urls(base)]


check(
    'a versioned base is asked once, an unversioned one also under /v1',
    list_urls('https://x.io/v1') == ['https://x.io/v1/models']
    and list_urls('https://x.io/api/paas/v4') == ['https://x.io/api/paas/v4/models']
    and main._openai_list_urls('https://x.io')
    == [('https://x.io/models', 'https://x.io'), ('https://x.io/v1/models', 'https://x.io/v1')],
)

ENVELOPE_CASES = (
    ('openai', ['alpha', 'zeta'], ['zeta', 'alpha']),
    ('bare', ['m-a', 'm-b'], ['m-a', 'm-b']),
    ('named', ['g-1', 'g-2', 'g-3'], ['g-1', 'g-2', 'g-3']),
)


async def check_openai_envelopes():
    # 2. OpenAI Compatible: envelopes other than OpenAI's connect AND list afterwards.
    for mode, expected, _ in ENVELOPE_CASES:
        forget_gateways()
        base = start_gateway(mode)
        reply = await connect_openai(base=base + '/v1', key='k', add=True)
        check(
            f'OpenAI Compatible connects to a gateway answering the {mode!r} shape',
            reply.get('ok') and reply.get('listed'),
            reply,
        )
        index = await listed(OA)
        check(
            f'...and the picker lists its models ({mode})',
            index['models'] == expected and index.get('live'),
            index,
        )


async def check_base_without_version():
    # 3. A Base URL typed without /v1: the list is found under /v1 and THAT address is saved.
    forget_gateways()
    base = start_gateway('openai')
    reply = await connect_openai(base=base, key='k', add=True)
    check(
        'a Base URL without /v1 connects without asking for a model name',
        reply.get('ok') and reply.get('listed'),
        reply,
    )
    check(
        'the saved address is the one chat needs ({base}/v1)',
        model()['openai_compat_base'] == base + '/v1',
        model()['openai_compat_base'],
    )
    index = await listed(OA)
    check(
        'the picker lists the models found under /v1', index['models'] == ['alpha', 'zeta'], index
    )

    # A refused key is never tried on a second path.
    forget_gateways()
    base = start_gateway('refuses_key')
    reply = await connect_openai(base=base + '/v1', key='bad', add=True)
    check(
        'a refused key says so and saves nothing',
        not reply.get('ok')
        and '401' in reply.get('error', '')
        and not adv_keys.gateways(model(), OA),
        reply,
    )

    # 4. A machine that saved an address before Naota checked it (three old fields, nothing else).
    forget_gateways()
    base = start_gateway('openai')
    save_legacy_gateway('openai_compat', base, 'k')  # saved blindly, version left off
    index = await listed(OA)
    check(
        'an old machine with the version left off gets its list',
        index['models'] == ['alpha', 'zeta'],
        index,
    )
    check(
        '...and its address is repaired so the picked model can chat',
        model()['openai_compat_base'] == base + '/v1',
        model()['openai_compat_base'],
    )


async def check_reasons():
    # 5. Nothing to list: the reason is a sentence naming the host and what to do.
    for provider, version_suffix in ((OA, '/v1'), (AC, '')):
        forget_gateways()
        base = start_gateway('silent')
        save_legacy_gateway(adv_keys._SPEC[provider]['legacy'], base + version_suffix, 'k')
        index = await listed(provider)
        reason = index.get('error') or ''
        check(
            f'{provider}: an empty list comes with a reason',
            index['models'] == [] and bool(reason),
            index,
        )
        check(
            f'{provider}: the reason names the gateway and the card, with the cause',
            adv_keys.host(base) in reason
            and main._card_label(main._provider_def(provider)) in reason
            and 'HTTP 404' in reason,
            reason,
        )
        check(
            f'{provider}: no raw exception and no placeholder left in it',
            '{' not in reason and 'Error' not in reason and 'Traceback' not in reason,
            reason,
        )

    forget_gateways()
    base = start_gateway('refuses_key')
    save_legacy_gateway('openai_compat', base + '/v1', 'bad')
    index = await listed(OA)
    check(
        'a refused key is named as the cause',
        '401' in (index.get('error') or '') and 'key' in index['error'].lower(),
        index,
    )
    check(
        '...and the key went to one path only',
        REQUESTED.get(port_of(base)) == ['/v1/models'],
        REQUESTED.get(port_of(base)),
    )


async def check_typed_models():
    # 6. A typed model name stays in the picker next to the gateway's own list.
    forget_gateways()
    base = start_gateway('openai')
    reply = await connect_openai(base=base + '/v1', key='k', add=True, models='my-private-model')
    index = await listed(OA)
    saved_models = ['my-private-model', 'alpha', 'zeta']
    check(
        "OpenAI Compatible keeps a typed model first, then the gateway's list",
        reply.get('ok') and index['models'] == saved_models,
        index,
    )
    BEHAVIOUR[port_of(base)] = 'silent'  # the gateway stops listing: the saved models remain
    index = await listed(OA)
    check(
        'a gateway that stops listing still shows the saved models',
        index['models'] == saved_models,
        index,
    )

    # A seller that lists nothing: the typed name is the whole list.
    forget_gateways()
    base = start_gateway('silent')
    reply = await connect_openai(base=base + '/v1', key='k', add=True)
    check(
        'a seller with no list asks for a model name',
        not reply.get('ok') and reply.get('need_models'),
        reply,
    )
    reply = await connect_openai(base=base + '/v1', key='k', add=True, models='only-one')
    index = await listed(OA)
    check(
        '...and the typed name is what the picker shows',
        reply.get('ok') and index['models'] == ['only-one'],
        index,
    )


async def check_claude_compatible():
    # 7. Claude Compatible: the same envelopes, typed names kept.
    for mode, _, expected in ENVELOPE_CASES:
        forget_gateways()
        base = start_gateway(mode)
        reply = await connect_anthropic(base=base, key='k', add=True)
        check(
            f'Claude Compatible connects to a gateway answering the {mode!r} shape',
            reply.get('ok') and reply.get('listed'),
            reply,
        )
        index = await listed(AC)
        check(f'...and the picker lists its models ({mode})', index['models'] == expected, index)
    forget_gateways()
    base = start_gateway('silent')
    reply = await connect_anthropic(base=base, key='k', add=True, models='claude-x')
    index = await listed(AC)
    check(
        'Claude Compatible with no list shows the typed model',
        reply.get('ok') and index['models'] == ['claude-x'],
        index,
    )


async def check_websites_are_not_apis():
    # 8. A website answering every path with a page is not an API.
    forget_gateways()
    base = start_gateway('site_only')
    reply = await connect_openai(base=base, key='k', add=True, models='typed')
    check(
        'OpenAI Compatible refuses an address where only a web page answers',
        not reply.get('ok')
        and not adv_keys.gateways(model(), OA)
        and '/v1' in reply.get('error', ''),
        reply,
    )
    reply = await connect_anthropic(base=base + '/panel', key='k', add=True, models='typed')
    check(
        'Claude Compatible refuses it too',
        not reply.get('ok') and not adv_keys.gateways(model(), AC),
        reply,
    )
    forget_gateways()
    base = start_gateway('site')  # the API lives under /v1, the website everywhere else
    reply = await connect_openai(base=base, key='k', add=True)
    check(
        'a site with its API under /v1 connects there',
        reply.get('ok') and model()['openai_compat_base'] == base + '/v1',
        reply,
    )


async def check_remembering_is_safe():
    # 9. Remembering a list never undoes what was saved while the gateway was being asked.
    forget_gateways()
    base = start_gateway('openai')
    await connect_openai(base=base + '/v1', key='k', add=True)
    read_before_call = cfgmod.read_settings()  # read before "the network call"
    meanwhile = cfgmod.read_settings()
    meanwhile['model']['groq_api_key'] = 'saved-meanwhile'  # the owner saves another card's key
    cfgmod.write_settings(meanwhile)
    main._remember_catalog(read_before_call, main._provider_def(OA), ['new-1', 'new-2'])
    current = model()
    check(
        'the list is remembered',
        current['catalog'][OA] == ['new-1', 'new-2'],
        current['catalog'].get(OA),
    )
    check(
        'what was saved meanwhile is still there',
        current.get('groq_api_key') == 'saved-meanwhile',
        current.get('groq_api_key'),
    )

    # The card moved to another gateway while the first was being asked: the first one's list is
    # not stored under the new gateway.
    forget_gateways()
    first_base, second_base = start_gateway('openai'), start_gateway('bare')
    await connect_openai(base=first_base + '/v1', key='k1', add=True)
    real_fetch = main._fetch_provider_models

    async def fetch_then_switch_gateway(provider, model_settings):
        ids = await real_fetch(provider, model_settings)
        # Meanwhile the owner removes gateway 1 and connects gateway 2.
        settings = cfgmod.read_settings()
        adv_keys.forget(settings['model'], OA)
        adv_keys.add(settings['model'], OA, 'two', second_base + '/v1', 'k2', ['m-a', 'm-b'])
        cfgmod.write_settings(settings)
        return ids

    main._fetch_provider_models = fetch_then_switch_gateway
    try:
        main._PROV_MODELS_CACHE.clear()
        await main.provider_models_index(OA)
    finally:
        main._fetch_provider_models = real_fetch
    check(
        'a list fetched for the gateway before is not kept for the new one',
        OA not in main._PROV_MODELS_CACHE and model()['catalog'].get(OA) == ['m-a', 'm-b'],
        model()['catalog'].get(OA),
    )
    index = await main.provider_models_index(OA)
    check('the next ask lists the new gateway', index['models'] == ['m-a', 'm-b'], index)


async def run_gateway_scenarios():
    await check_openai_envelopes()
    await check_base_without_version()
    await check_reasons()
    await check_typed_models()
    await check_claude_compatible()
    await check_websites_are_not_apis()
    await check_remembering_is_safe()


asyncio.run(run_gateway_scenarios())

if fails:
    print(f'\n{len(fails)} FAILED:')
    for label in fails:
        print('  - ' + label)
    raise SystemExit(1)
print('\nAll green.')
