"""Keeps a Naota whose address got out away from search results and AI crawlers.

A dashboard open to the Internet (VPS, Cloudflare Tunnel, Tailscale Funnel) will be found: its
domain appears in certificate transparency logs, a link pasted in a group chat gets crawled, and
device search engines (Shodan, Censys) scan every address. The login gate already keeps the data
behind a password; this module keeps the address itself out of search results and stops AI
crawlers from reading even the login page.

Three layers, each sufficient for the bots that respect it:

1. `X-Robots-Tag: noindex, ...` on EVERY HTTP answer (the BotShield middleware), so any page a
   search engine does reach (login, share links, error pages) is dropped from its results.
2. `/robots.txt` (`robots_txt()`) tells AI crawlers, SEO tools and every unknown robot to fetch
   nothing.
3. A 403 for a request whose User-Agent says it is a crawler, AI agent, SEO tool or device
   scanner, or that signs itself as a bot (`Signature-Agent`, the Web Bot Auth standard ChatGPT
   agent uses). This catches the ones that ignore robots.txt.

robots.txt deliberately does NOT disallow the big search engines. An engine only removes a URL it
can fetch: a URL blocked in robots.txt is never fetched, its noindex is never seen, and Google may
still list the bare link when another page points to it (Google Search Central, "Block Search
indexing with noindex"). Letting Googlebot in and answering 403 plus noindex is what removes a
leaked link for good, so do not move the search engines into the Disallow group.

Never blocked:
- requests from this machine itself (loopback, no forwarding header): Naota's own tools and
  engines;
- machine endpoints outside services must reach (webhooks, OAuth callbacks, the MCP hub, plugin
  routes under /ext/ and /.well-known/ such as Naota Gate for ChatGPT and Claude), see `exempt()`;
- share links under /s/: a link the owner hands out stays readable by whatever opens it, AI
  assistants included (still with noindex, so it never reaches search results);
- link previews (facebookexternalhit, TelegramBot, Zalo, Slackbot, Discordbot, Twitterbot...):
  they are on no list, so a share link pasted in a chat still shows its card;
- plain HTTP clients (curl, python-requests, httpx, the claude CLI), which the Naota CLI and
  scripts use.

`NAOTA_BLOCK_BOTS=0` switches the 403 off, an escape hatch for an integration whose User-Agent
happens to match. The noindex header and robots.txt remain: on a private dashboard they are free.
"""

from __future__ import annotations

import os

# Sent on every answer. noai/noimageai are not a formal standard, but some AI crawlers honour
# them and engines that do not simply ignore unknown values.
ROBOTS_TAG = 'noindex, nofollow, noarchive, nosnippet, noimageindex, noai, noimageai'

# AI crawlers, AI assistants fetching for a user, and dataset builders that sell to AI. Each entry
# is the robots.txt token and, lowercased, a piece of the User-Agent the bot sends
# (Google-Extended and Applebot-Extended exist only as robots.txt tokens; listing them is free).
# Sources: each vendor's crawler docs and the ai-robots-txt project. Keep entries specific, since
# a short common word would match real browsers.
AI_AGENTS = (
    # OpenAI
    'GPTBot',
    'ChatGPT-User',
    'OAI-SearchBot',
    # Anthropic
    'ClaudeBot',
    'Claude-Web',
    'Claude-User',
    'Claude-SearchBot',
    'anthropic-ai',
    # Google's AI uses (Googlebot is a search engine and sits below)
    'Google-Extended',
    'GoogleOther',
    'Google-CloudVertexBot',
    # Apple, Amazon, Meta, ByteDance
    'Applebot-Extended',
    'Amazonbot',
    'NovaAct',
    'Meta-ExternalAgent',
    'Meta-ExternalFetcher',
    'FacebookBot',
    'Bytespider',
    'TikTokSpider',
    # Perplexity, Mistral, Cohere, You.com, DuckDuckGo's assistant, Allen Institute, Phind
    'PerplexityBot',
    'Perplexity-User',
    'MistralAI-User',
    'cohere-ai',
    'cohere-training-data-crawler',
    'YouBot',
    'DuckAssistBot',
    'AI2Bot',
    'PhindBot',
    # Dataset builders and scrapers that feed AI
    'CCBot',
    'Diffbot',
    'omgili',
    'Webzio-Extended',
    'Timpibot',
    'ImagesiftBot',
    'img2dataset',
    'PanguBot',
    'Kangaroo Bot',
    'iaskspider',
    'ICC-Crawler',
    'VelenPublicWebCrawler',
    'FriendlyCrawler',
    'Brightbot',
    'Scrapy',
    'FirecrawlAgent',
)

# Search engines and web archives. robots.txt lets the main ones in (see the module docstring);
# the 403 they then get is what removes a page from their index.
SEARCH_ENGINES_UA = (
    'googlebot',
    'google-inspectiontool',
    'storebot-google',
    'adsbot-google',
    'mediapartners-google',
    'bingbot',
    'bingpreview',
    'adidxbot',
    'msnbot',
    'slurp',
    'duckduckbot',
    'duckduckgo-favicons-bot',
    'yandexbot',
    'yandex.com/bots',
    'baiduspider',
    'applebot',
    'coccocbot',
    'seznambot',
    'sogou web spider',
    '360spider',
    'yeti/',
    'daumoa',
    'petalbot',
    'qwantbot',
    'mojeekbot',
    'exabot',
    'ia_archiver',
    'archive.org_bot',
)

# Search engines robots.txt names on purpose so they fetch, see 403 plus noindex and drop the
# page. Each must also match SEARCH_ENGINES_UA (test_bot_shield.py checks).
SEARCH_ENGINES_ROBOTS = (
    'Googlebot',
    'Bingbot',
    'Slurp',
    'DuckDuckBot',
    'Applebot',
    'YandexBot',
    'Baiduspider',
    'coccocbot',
    'SeznamBot',
    'PetalBot',
    'Yeti',
)

# SEO tools publish link databases that would list the address.
SEO_TOOLS_UA = (
    'ahrefsbot',
    'ahrefssiteaudit',
    'semrushbot',
    'siteauditbot',
    'mj12bot',
    'dotbot',
    'blexbot',
    'dataforseobot',
    'serpstatbot',
    'barkrowler',
    'megaindex',
    'screaming frog',
    'rogerbot',
    'seokicks',
    'linkpadbot',
    'zoominfobot',
    'awariobot',
)

# Device search engines and Internet-wide scanners record the page title of every server they
# meet, which is how an exposed admin panel is looked up later.
SCANNERS_UA = (
    'censysinspect',
    'zgrab',
    'expanse, a palo alto',
    'internetmeasurement',
    'netcraftsurveyagent',
    'l9explore',
    'l9tcpid',
    'shodan',
    'modatscanner',
)

# Checked in this order; the first family with a matching token names the bot.
_FAMILIES = (
    ('ai', tuple(token.lower() for token in AI_AGENTS)),
    ('search', SEARCH_ENGINES_UA),
    ('seo', SEO_TOOLS_UA),
    ('scanner', SCANNERS_UA),
)

# Paths outside services must reach whatever User-Agent they send. Mirrors the public machine
# endpoints in main._AUTH_PUBLIC_*; none is a page meant for people.
MACHINE_PREFIXES = ('/hooks/', '/ext/', '/.well-known/', '/chatbot-api/', '/s/')
MACHINE_EXACT = frozenset(
    {
        '/robots.txt',
        '/health',
        '/tls-check',
        '/hub/mcp',
        '/whatsapp/webhook',
        '/messenger/webhook',
        '/threads/webhook',
        '/zalo-oa/webhook',
        '/wechat/webhook',
        '/connect/oauth/callback',
        '/messenger/oauth/callback',
        '/threads/oauth/callback',
        '/zalo-oa/oauth/callback',
        '/threads/uninstall',
        '/threads/delete',
        '/messenger/privacy',
    }
)

# A proxy or tunnel on this machine also connects from 127.0.0.1 but adds one of these headers; a
# local tool does not. main._direct_local_request shares this tuple.
FORWARD_HEADERS = ('x-forwarded-for', 'x-real-ip', 'forwarded', 'cf-connecting-ip')

_SWITCH_OFF = frozenset({'0', 'false', 'no', 'off'})
_REFUSAL = b'Naota is private. Automated access is not allowed.\n'
_LOOPBACK = ('127.0.0.1', '::1')
_TAG_HEADER = b'x-robots-tag'


def block_enabled() -> bool:
    """The 403 layer stays on unless NAOTA_BLOCK_BOTS turns it off. Read on each request, so a
    test or an env change applies without a restart."""
    switch = os.getenv('NAOTA_BLOCK_BOTS', '') or ''
    return switch.strip().lower() not in _SWITCH_OFF


def classify(user_agent: str, signature_agent: str = '') -> str:
    """The kind of bot a request declares itself to be: "ai", "search", "seo", "scanner",
    "signed-agent", or "" when it declares none.

    Pure, and based only on what the request says about itself. A bot posing as Chrome passes
    here; the login gate is what guards the data either way."""
    if (signature_agent or '').strip():
        return 'signed-agent'
    agent = (user_agent or '').lower()
    if agent:
        for family, tokens in _FAMILIES:
            for token in tokens:
                if token in agent:
                    return family
    return ''


def _zalo_verifier(path: str) -> bool:
    # Zalo's domain check fetches /zalo_verifier<code>.html at the root (see main._auth_guard).
    if '/' in path[1:]:
        return False
    return path.startswith('/zalo_verifier') and path.endswith('.html')


def exempt(path: str) -> bool:
    """Machine endpoints (webhooks, OAuth callbacks, MCP, plugin routes) and robots.txt, which
    are never answered 403."""
    if path in MACHINE_EXACT:
        return True
    if path.startswith(MACHINE_PREFIXES):
        return True
    return _zalo_verifier(path)


def _agent_block(comment: str, names, rule: str) -> list:
    return [comment, *('User-agent: ' + name for name in names), rule, '']


def robots_txt() -> str:
    """Body of /robots.txt, built from the lists above so it always agrees with the 403."""
    parts = [
        '# Naota is a private dashboard. Nothing here may be indexed or used to train or feed AI.',
        '',
    ]
    parts += _agent_block('# AI crawlers and assistants: fetch nothing.', AI_AGENTS, 'Disallow: /')
    parts += [
        '# Search engines are NOT disallowed here on purpose. Every answer they get is 403 with',
        '# X-Robots-Tag: noindex, and a crawler only drops a page it is able to fetch. A robots.txt block',
    ]
    parts += _agent_block(
        '# would leave a leaked link listed with no description instead of removing it.',
        SEARCH_ENGINES_ROBOTS,
        'Disallow:',
    )
    parts += _agent_block('# Everyone else, SEO tools and scanners included.', ['*'], 'Disallow: /')
    return '\n'.join(parts)


def _from_this_machine(scope, headers: dict) -> bool:
    peer = scope.get('client') or ('', 0)
    address = peer[0] if peer else ''
    if address not in _LOOPBACK:
        return False
    for name in FORWARD_HEADERS:
        if headers.get(name):
            return False
    return True


def _lower_headers(scope) -> dict:
    found = {}
    for key, value in scope.get('headers') or []:
        found[key.decode('latin-1').lower()] = value.decode('latin-1')
    return found


class BotShield:
    """ASGI middleware that adds X-Robots-Tag to every HTTP answer and answers declared bots 403.

    Plain ASGI instead of @app.middleware("http"), so streaming answers (chat, SSE) pass through
    without buffering, and it runs ahead of the auth and CSRF gates so a refused crawler costs no
    session lookup."""

    def __init__(self, app, enabled=block_enabled):
        self.app = app
        self.enabled = enabled
        self._tag = ROBOTS_TAG.encode('latin-1')

    def _refuses(self, scope) -> bool:
        if exempt(scope.get('path') or '') or not self._enabled():
            return False
        headers = _lower_headers(scope)
        declared = classify(headers.get('user-agent', ''), headers.get('signature-agent', ''))
        return bool(declared) and not _from_this_machine(scope, headers)

    async def _refuse(self, send) -> None:
        head = [
            (b'content-type', b'text/plain; charset=utf-8'),
            (b'content-length', str(len(_REFUSAL)).encode()),
            (b'cache-control', b'no-store'),
            (_TAG_HEADER, self._tag),
        ]
        await send({'type': 'http.response.start', 'status': 403, 'headers': head})
        await send({'type': 'http.response.body', 'body': _REFUSAL})

    async def __call__(self, scope, receive, send):
        if scope.get('type') != 'http':
            await self.app(scope, receive, send)
            return
        if self._refuses(scope):
            await self._refuse(send)
            return
        tag = self._tag

        async def tagged_send(message):
            if message.get('type') == 'http.response.start':
                head = list(message.get('headers') or [])
                # A route that set its own X-Robots-Tag (say, a plugin page meant to be public)
                # keeps it.
                if all(name.lower() != _TAG_HEADER for name, _ in head):
                    head.append((_TAG_HEADER, tag))
                    message = dict(message, headers=head)
            await send(message)

        await self.app(scope, receive, tagged_send)

    def _enabled(self) -> bool:
        try:
            return bool(self.enabled())
        except Exception:  # noqa: BLE001 - an unreadable switch keeps the protection on
            return True
