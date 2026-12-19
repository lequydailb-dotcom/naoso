"""bot_shield.py keeps a leaked admin link out of search engines and away from AI crawlers.

    python tests/run.py bot_shield      (offline)

If the admin address of a Naota install gets out, it should not be indexed or read by AI bots.
The shield works in three layers: an X-Robots-Tag noindex header on every response, a /robots.txt,
and a 403 for any request whose User-Agent says it is a crawler, AI agent, SEO tool or scanner.
The mistakes this file is here to catch:

  - a real browser, an in-app browser (Zalo, Facebook, Coc Coc, Naver) or a link preview being
    treated as a bot;
  - a webhook, OAuth callback, MCP endpoint, plugin route (Naota Gate) or share link getting a 403
    just because of the caller's User-Agent;
  - robots.txt being "fixed" to disallow Googlebot, which would keep a leaked link listed rather
    than get it removed;
  - the middleware sitting anywhere but outermost, so the login gate's 401 leaves without noindex.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import urllib.robotparser

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-botshield-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-botshield-brains-')
os.environ.pop('NAOTA_BLOCK_BOTS', None)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from starlette.applications import Starlette  # noqa: E402
from starlette.responses import PlainTextResponse, StreamingResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import bot_shield as bs  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


def robots_tag(response):
    return response.headers.get('x-robots-tag', '')


def has_noindex(response):
    return 'noindex' in robots_tag(response)


# 1. Telling bots apart from people. Each User-Agent below is a real one, mapped to its class.
KNOWN_BOTS = {
    'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.2; +https://openai.com/gptbot)': 'ai',
    'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; ChatGPT-User/1.0; +https://openai.com/bot': 'ai',
    'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ClaudeBot/1.0; +claudebot@anthropic.com)': 'ai',
    'Claude-User (claude-code/2.1.0; +https://support.anthropic.com/)': 'ai',
    'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)': 'ai',
    'CCBot/2.0 (https://commoncrawl.org/faq/)': 'ai',
    'Mozilla/5.0 (Linux; Android 5.0) AppleWebKit/537.36 (KHTML, like Gecko) Mobile Safari/537.36 (compatible; Bytespider; spider-feedback@bytedance.com)': 'ai',
    'meta-externalagent/1.1 (+https://developers.facebook.com/docs/sharing/webmasters/crawler)': 'ai',
    'Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)': 'search',
    'Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm) Chrome/116.0 Safari/537.36': 'search',
    'Mozilla/5.0 (compatible; coccocbot-web/1.0; +http://help.coccoc.com/searchengine)': 'search',
    'Mozilla/5.0 (compatible; YandexBot/3.0; +http://yandex.com/bots)': 'search',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15 (Applebot/0.1; +http://www.apple.com/go/applebot)': 'search',
    'Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)': 'seo',
    'Mozilla/5.0 (compatible; SemrushBot/7~bl; +http://www.semrush.com/bot.html)': 'seo',
    'Mozilla/5.0 (compatible; CensysInspect/1.1; +https://about.censys.io/)': 'scanner',
    'Mozilla/5.0 zgrab/0.x': 'scanner',
    'Expanse, a Palo Alto Networks company, searches across the global IPv4 space multiple times per day': 'scanner',
}
for agent_string, expected_class in KNOWN_BOTS.items():
    got = bs.classify(agent_string)
    check(f'{expected_class}: {agent_string[:60]}', got == expected_class, got)

check(
    'a request signed as a bot (Web Bot Auth, ChatGPT agent) is a bot even with a Chrome UA',
    bs.classify('Mozilla/5.0 Chrome/131.0 Safari/537.36', '"https://chatgpt.com"')
    == 'signed-agent',
)

NOT_BOTS = (
    # Browsers, in-app ones included, some with names close to a crawler's.
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) coc_coc_browser/131.0 Chrome/125.0 Safari/537.36',
    'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Mobile Safari/537.36 Zalo android/12100000',
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 [FBAN/FBIOS;FBAV/470.0]',
    'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Mobile Safari/537.36 NAVER(inapp; search; 2000; 12.6.6)',
    'Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36 SogouMobileBrowser/5.40',
    'Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 YaBrowser/24.10 Safari/537.36',
    'Mozilla/5.0 (Linux; Android 13; SAMSUNG SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) SamsungBrowser/26.0 Chrome/122.0 Mobile Safari/537.36',
    # Link previews: pasting a share link into a chat must still render its card.
    'facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)',
    'TelegramBot (like TwitterBot)',
    'Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)',
    'Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)',
    'Twitterbot/1.0',
    'WhatsApp/2.23.20.0',
    'LinkedInBot/1.0 (compatible; Mozilla/5.0; Apache-HttpClient +http://www.linkedin.com)',
    'facebookexternalua',
    # The Naota CLI, scripts, MCP clients and uptime monitors.
    'curl/8.5.0',
    'python-requests/2.32.3',
    'python-httpx/0.27.2',
    'claude-code/2.1.0',
    'openai-mcp/1.0.0',
    'Mozilla/5.0+(compatible; UptimeRobot/2.0; http://www.uptimerobot.com/)',
    'GitHub-Hookshot/abc123',
    '',
)
for agent_string in NOT_BOTS:
    got = bs.classify(agent_string)
    check(f"not a bot: {agent_string[:60] or '(no User-Agent)'}", got == '', got)


def classify_token(token):
    return bs.classify(f'Mozilla/5.0 (compatible; {token}/1.0)')


# robots.txt must not promise more than the server enforces: every name it lists is also refused.
for token in bs.AI_AGENTS:
    check(f'robots.txt AI name {token} is also answered 403', classify_token(token) == 'ai')
for token in bs.SEARCH_ENGINES_ROBOTS:
    check(
        f'robots.txt search engine {token} is answered 403 + noindex',
        classify_token(token) == 'search',
    )

# 2. What robots.txt allows.
robots_text = bs.robots_txt()
robots = urllib.robotparser.RobotFileParser()
robots.parse(robots_text.splitlines())

AI_CRAWLERS = (
    'GPTBot',
    'ClaudeBot',
    'CCBot',
    'PerplexityBot',
    'Google-Extended',
    'Applebot-Extended',
    'Bytespider',
)
for crawler in AI_CRAWLERS:
    check(
        f'robots.txt: {crawler} may fetch nothing',
        not robots.can_fetch(crawler, '/') and not robots.can_fetch(crawler, '/s/x/'),
    )
for crawler in ('AhrefsBot', 'SemrushBot', 'SomeNewCrawler'):
    check(
        f'robots.txt: {crawler} (falls under *) may fetch nothing',
        not robots.can_fetch(crawler, '/'),
    )
# CANARY. Search engines only drop pages they are allowed to fetch; disallow them and a leaked
# link can linger in results as a bare URL.
for crawler in ('Googlebot', 'Bingbot', 'coccocbot', 'Applebot'):
    check(
        f'CANARY robots.txt: {crawler} may fetch, to read the 403 + noindex',
        robots.can_fetch(crawler, '/'),
    )
check(
    'robots.txt has no em or en dash',
    '\u2014' not in robots_text and '\u2013' not in robots_text,
)

# 3. Machine endpoints are exempt; everything else stays guarded.
EXEMPT_PATHS = (
    '/robots.txt',
    '/hooks/abc123',
    '/ext/naota.gate/mcp',
    '/.well-known/oauth-authorization-server',
    '/hub/mcp',
    '/chatbot-api/v1/turn',
    '/whatsapp/webhook',
    '/messenger/webhook',
    '/zalo-oa/webhook',
    '/threads/webhook',
    '/wechat/webhook',
    '/connect/oauth/callback',
    '/messenger/privacy',
    '/zalo_verifier123.html',
    '/health',
    '/s/abc/',
    '/s/abc/data.json',
)
GUARDED_PATHS = (
    '/',
    '/s',
    '/static/app.js',
    '/auth/login',
    '/agents',
    '/hub/other',
    '/hooksx',
    '/zalo_verifier/../agents.html',
    '/health/loop',
    '/robots.txt.bak',
)
for path in EXEMPT_PATHS:
    check(f'machine endpoint exempt: {path}', bs.exempt(path))
for path in GUARDED_PATHS:
    check(f'page still guarded: {path}', not bs.exempt(path))


# 4. The middleware wrapped around a tiny app.
async def dashboard_page(request):
    return PlainTextResponse('dashboard')


async def page_with_own_tag(request):
    return PlainTextResponse('public plugin page', headers={'X-Robots-Tag': 'all'})


async def streamed_page(request):
    async def two_chunks():
        yield b'a'
        yield b'b'

    return StreamingResponse(two_chunks(), media_type='text/plain')


shielded = bs.BotShield(
    Starlette(
        routes=[
            Route('/', dashboard_page),
            Route('/robots.txt', dashboard_page),
            Route('/hooks/x', dashboard_page, methods=['POST']),
            Route('/own', page_with_own_tag),
            Route('/stream', streamed_page),
        ]
    )
)
client = TestClient(shielded)
BROWSER = {'user-agent': NOT_BOTS[0]}
GPT = {'user-agent': 'Mozilla/5.0 (compatible; GPTBot/1.2; +https://openai.com/gptbot)'}

resp = client.get('/', headers=BROWSER)
check(
    'a browser gets the page',
    resp.status_code == 200 and resp.text == 'dashboard',
    resp.status_code,
)
check('every answer carries X-Robots-Tag noindex', has_noindex(resp), resp.headers)

resp = client.get('/', headers=GPT)
check('CANARY: GPTBot gets 403', resp.status_code == 403, resp.status_code)
check('the 403 itself says noindex', has_noindex(resp))
check('the 403 shows none of the page', 'dashboard' not in resp.text)

resp = client.get('/', headers={'user-agent': 'Mozilla/5.0 (compatible; Googlebot/2.1)'})
check(
    'Googlebot gets 403 (drops the page from the index)', resp.status_code == 403, resp.status_code
)
resp = client.get('/', headers={**BROWSER, 'signature-agent': '"https://chatgpt.com"'})
check('a signed agent with a Chrome UA gets 403', resp.status_code == 403, resp.status_code)
resp = client.get('/robots.txt', headers=GPT)
check('GPTBot can still read robots.txt', resp.status_code == 200, resp.status_code)
resp = client.post('/hooks/x', headers=GPT)
check(
    'a webhook is never answered 403 for its User-Agent', resp.status_code == 200, resp.status_code
)
resp = client.get('/own', headers=BROWSER)
check(
    'a route that set its own X-Robots-Tag keeps it',
    resp.headers.get('x-robots-tag') == 'all',
    resp.headers,
)
resp = client.get('/stream', headers=BROWSER)
check('a streamed answer passes whole, with the header', resp.text == 'ab' and has_noindex(resp))

os.environ['NAOTA_BLOCK_BOTS'] = '0'
resp = client.get('/', headers=GPT)
check('NAOTA_BLOCK_BOTS=0 lets declared bots through', resp.status_code == 200, resp.status_code)
check('... and still sends noindex', has_noindex(resp))
os.environ.pop('NAOTA_BLOCK_BOTS')


def status_from(client_addr, headers):
    """Call the shield with a hand-built ASGI scope so the client address can be chosen."""
    messages = []

    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}

    async def send(message):
        messages.append(message)

    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': 'GET',
        'scheme': 'http',
        'path': '/',
        'raw_path': b'/',
        'query_string': b'',
        'root_path': '',
        'server': ('127.0.0.1', 7777),
        'client': client_addr,
        'headers': [(k.encode('latin-1'), v.encode('latin-1')) for k, v in headers.items()],
    }
    asyncio.run(shielded(scope, receive, send))
    return next(m['status'] for m in messages if m['type'] == 'http.response.start')


LOCAL = ('127.0.0.1', 5000)
check(
    "a tool on this machine is never blocked (Naota's own engines)", status_from(LOCAL, GPT) == 200
)
check(
    'CANARY: a tunnel or proxy on this machine does not count as local',
    status_from(LOCAL, {**GPT, 'x-forwarded-for': '203.0.113.9'}) == 403,
)
check(
    '... nor does Cloudflare Tunnel',
    status_from(LOCAL, {**GPT, 'cf-connecting-ip': '203.0.113.9'}) == 403,
)

# 5. The real app: shield outermost, robots.txt public, the dashboard tagged.
os.environ['NAOTA_REQUIRE_LOGIN'] = '1'
import main  # noqa: E402

stack = main.app.user_middleware
check(
    'main wires BotShield as the OUTERMOST middleware',
    bool(stack) and stack[0].cls is bs.BotShield,
    [getattr(m.cls, '__name__', m.cls) for m in stack[:3]],
)
check('/robots.txt is an exact public path', '/robots.txt' in main._AUTH_PUBLIC_EXACT)
check(
    'main and bot_shield share one forwarding-header list',
    main._FORWARD_HEADERS is bs.FORWARD_HEADERS,
)

app_client = TestClient(main.app)
resp = app_client.get('/robots.txt', headers=BROWSER)
check(
    'main serves robots.txt with no session, login on',
    resp.status_code == 200 and 'GPTBot' in resp.text,
    resp.status_code,
)
resp = app_client.get('/agents', headers=BROWSER)
check(
    "the login gate's 401 also carries noindex",
    resp.status_code == 401 and has_noindex(resp),
    (resp.status_code, resp.headers.get('x-robots-tag')),
)
resp = app_client.get('/', headers=GPT)
check('main answers GPTBot 403 on the dashboard', resp.status_code == 403, resp.status_code)
resp = app_client.get(
    '/s/anything/', headers={'user-agent': 'Mozilla/5.0 (compatible; ClaudeBot/1.0)'}
)
check(
    'a share link is never answered 403, even to an AI bot',
    resp.status_code != 403,
    resp.status_code,
)
check('a share link still carries noindex', has_noindex(resp), resp.headers.get('x-robots-tag'))

index_html = (ROOT / 'dashboard' / 'index.html').read_text(encoding='utf-8')
check(
    'dashboard index.html carries <meta name=robots noindex>',
    '<meta name="robots" content="noindex' in index_html,
)

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('ALL PASS')
