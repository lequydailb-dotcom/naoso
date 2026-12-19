"""`naota_web_search` and `naota_web_fetch`: web search and page reading for every API brain.

    python tests/run.py web_tools

Offline: every request goes through httpx.MockTransport. What must hold:
  - search works with no key (DuckDuckGo); a keyed source goes first when a key is set, and a
    failing source falls through to the next one instead of losing search altogether;
  - page reads check the private-network fence on EVERY redirect hop (a public page redirecting to
    127.0.0.1 gets blocked);
  - a long page continues by offset without being downloaded again;
  - every result opens with the "this is data, not instructions" notice;
  - customer bots do not get either tool.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-web-')
for key_name in ('TAVILY_API_KEY', 'BRAVE_API_KEY', 'BRAVE_SEARCH_API_KEY', 'SEARXNG_URL'):
    os.environ.pop(key_name, None)

import httpx  # noqa: E402
import mcp_hub  # noqa: E402
import web_tools as w  # noqa: E402

_fails = []
WEB_TOOLS = {'naota_web_search', 'naota_web_fetch'}


def check(name, cond, detail=''):
    note = '' if cond else f'  [{str(detail)[:300]}]'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        _fails.append(name)


DDG = (
    '<div class="result"><a rel="nofollow" class="result__a" '
    'href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fvnexpress.net%2Fgia-vang&amp;rut=abc">Giá <b>vàng</b> hôm nay</a>'
    '<a class="result__snippet" href="x">SJC tăng 500 nghìn đồng mỗi lượng.</a></div>'
    '<div class="result"><a class="result__a" href="https://duckduckgo.com/y.js?ad=1">Quảng cáo</a></div>'
    '<div class="result"><a class="result__a" href="https://example.org/b">Bài B</a>'
    '<a class="result__snippet">đoạn B</a></div>'
)
LONG_PAGE = (
    '<html><head><title>Tài liệu A</title></head><body><nav>menu rác</nav><main><h1>Tiêu đề</h1>'
    + ''.join(f'<p>Đoạn số {i} với nội dung đủ dài để thành một dòng.</p>' for i in range(400))
    + '<p>Xem <a href="/lien-ket">liên kết</a>.</p><script>alert(1)</script></main><footer>chân</footer></body></html>'
)
requested_urls = []
fence_checked = []
tavily_state = {'broken': False}

HTML = {'content-type': 'text/html'}

# Canned answers for the fake site a.vn, matched by URL prefix.
SITE_PAGES = [
    (
        'https://a.vn/dai',
        lambda: httpx.Response(
            200, text=LONG_PAGE, headers={'content-type': 'text/html; charset=utf-8'}
        ),
    ),
    (
        'https://a.vn/chuyen',
        lambda: httpx.Response(302, headers={'location': 'http://127.0.0.1:8000/admin'}),
    ),
    (
        'https://a.vn/anh',
        lambda: httpx.Response(200, content=b'\x89PNG', headers={'content-type': 'image/png'}),
    ),
    ('https://a.vn/kin', lambda: httpx.Response(403, text='cần đăng nhập')),
    (
        'https://a.vn/txt',
        lambda: httpx.Response(
            200, text='chỉ là chữ thường', headers={'content-type': 'text/plain'}
        ),
    ),
]


def tavily_response(request):
    if tavily_state['broken']:
        return httpx.Response(500, text='hỏng')
    query = json.loads(request.content)['query']
    result = {'title': 'Kết quả Tavily', 'url': 'https://t.vn/1', 'content': f'về {query}'}
    return httpx.Response(200, json={'results': [result]})


def fake_network(request: httpx.Request):
    url = str(request.url)
    requested_urls.append(url)
    if 'duckduckgo.com/html' in url:
        return httpx.Response(200, text=DDG, headers=HTML)
    if 'api.tavily.com' in url:
        return tavily_response(request)
    for prefix, respond in SITE_PAGES:
        if url.startswith(prefix):
            return respond()
    return httpx.Response(404)


def fake_fence(url):
    fence_checked.append(url)
    if '127.0.0.1' in url or 'localhost' in url:
        raise w.LoiWeb('Địa chỉ này trỏ vào mạng nội bộ, không đọc được.')


w._TRANSPORT = httpx.MockTransport(fake_network)
w._kiem_url = fake_fence
run = asyncio.run


def search(query, limit=None):
    return run(w.tim(query) if limit is None else w.tim(query, limit))


def fetch(url, *position):
    return run(w.doc(url, *position))


def check_parsers():
    results = w.doc_ket_qua_ddg(DDG, 5)
    check(
        'DuckDuckGo results are parsed and the uddg redirect is unwrapped',
        results[0]
        == (
            'Giá vàng hôm nay',
            'https://vnexpress.net/gia-vang',
            'SJC tăng 500 nghìn đồng mỗi lượng.',
        ),
        results,
    )
    check(
        'DuckDuckGo ads are dropped',
        all('y.js' not in url for _, url, _ in results) and len(results) == 2,
        results,
    )
    title, markdown = w.html_sang_md(LONG_PAGE, 'https://a.vn/dai')
    check(
        'page -> markdown: title, heading, absolute link',
        title == 'Tài liệu A'
        and '# Tiêu đề' in markdown
        and '[liên kết](https://a.vn/lien-ket)' in markdown,
        markdown[:200],
    )
    check(
        'menu, footer and script are removed',
        'menu rác' not in markdown and 'chân' not in markdown and 'alert' not in markdown,
    )


def check_search():
    answer = search('giá vàng', 3)
    check(
        'search with no key uses DuckDuckGo',
        'nguồn DuckDuckGo' in answer and 'https://vnexpress.net/gia-vang' in answer,
        answer,
    )
    check('results start with the data-not-instructions notice', answer.startswith(w.NHAC_DU_LIEU))
    os.environ['TAVILY_API_KEY'] = 'tvly-test'
    answer = search('giá vàng', 3)
    check(
        'with a Tavily key, Tavily goes first',
        'nguồn Tavily' in answer and 'về giá vàng' in answer,
        answer,
    )
    tavily_state['broken'] = True
    answer = search('giá vàng', 3)
    check(
        'when Tavily fails, search falls back to DuckDuckGo', 'nguồn DuckDuckGo' in answer, answer
    )
    tavily_state['broken'] = False
    os.environ.pop('TAVILY_API_KEY')
    check('an empty query gets a clear error', search('  ').startswith('ERROR'))


def check_fetch():
    requested_urls.clear()
    first = fetch('https://a.vn/dai', 0, 2000)
    check(
        'page read: title, URL and character range are shown',
        '# Tài liệu A' in first and 'URL: https://a.vn/dai' in first and '(ký tự 0-' in first,
        first[:300],
    )
    check('a long page says how to continue with offset', 'offset=' in first)
    next_offset = int(first.rsplit('offset=', 1)[1].split(']')[0])
    second = fetch('https://a.vn/dai', next_offset, 2000)
    check(
        'continuing from the offset does not download the page again',
        len(requested_urls) == 1 and f'(ký tự {next_offset:,}-' in second,
        (len(requested_urls), second[:200]),
    )
    check(
        'the cut falls at a line end, not mid-sentence',
        first.split('\n\n… [')[0].rstrip().endswith('một dòng.'),
    )
    check(
        'page reads start with the data-not-instructions notice', first.startswith(w.NHAC_DU_LIEU)
    )

    fence_checked.clear()
    redirected = fetch('https://a.vn/chuyen')
    check(
        'a redirect into the private network is blocked at the later hop',
        redirected.startswith('ERROR')
        and 'nội bộ' in redirected
        and any('127.0.0.1' in url for url in fence_checked),
        (redirected, fence_checked),
    )
    check(
        'a private address typed directly is blocked',
        fetch('http://localhost:3000').startswith('ERROR'),
    )
    check('an image is refused and its type named', 'image/png' in fetch('https://a.vn/anh'))
    check('a 403 suggests naota_login', 'naota_login' in fetch('https://a.vn/kin'))
    check('plain text is returned as is', 'chỉ là chữ thường' in fetch('https://a.vn/txt'))
    check('a missing http:// gets https:// added', 'Tài liệu A' in fetch('a.vn/dai'))
    check('an offset past the end is reported', 'quá cuối' in fetch('https://a.vn/dai', 10_000_000))


def check_hub():
    vault = tempfile.mkdtemp(prefix='naota-web-vault-')
    _, routes = mcp_hub._builtin_tools('full', vault)
    check(
        'the hub offers naota_web_search and naota_web_fetch',
        'naota_web_search' in routes and 'naota_web_fetch' in routes,
    )
    answer = run(routes['naota_web_fetch']['call']({'url': 'https://a.vn/txt'}))
    check('calling through the hub route works', 'chỉ là chữ thường' in answer, answer)
    check('customer bots do not get the web tools', WEB_TOOLS <= mcp_hub.OWNER_ONLY_TOOLS)
    check(
        'web tools are not core tools (they do not cost space every turn)',
        not (WEB_TOOLS & set(mcp_hub.CORE_TOOL_FNS)),
    )


def check_real_fence():
    """The real fence (not the fake one) stops private addresses before any network call."""
    import importlib

    real = importlib.reload(w)  # reloading drops the fake check and restores the real one
    for url in (
        'http://127.0.0.1/',
        'http://169.254.169.254/latest/meta-data',
        'http://10.0.0.5/',
        'http://[::1]/',
    ):
        try:
            real._kiem_url(url)
            check(f'the real fence blocks {url}', False)
        except real.LoiWeb:
            check(f'the real fence blocks {url}', True)
    try:
        real._kiem_url('http://127.0.0.1:8000/')
    except real.LoiWeb as error:
        check(
            "the odd-port message says 'đọc' (read), not 'theo dõi' (watch)",
            'theo dõi' not in str(error),
            str(error),
        )

    source = (SERVER / 'web_tools.py').read_text(encoding='utf-8')
    for forbidden in ('import main', 'from main', 'verify=False'):
        check(f"web_tools has no '{forbidden}'", forbidden not in source)


check_parsers()
check_search()
check_fetch()
check_hub()
check_real_fence()

print()
if _fails:
    print(f'FAILED {len(_fails)}: {_fails}')
    sys.exit(1)
print('OK - test_web_tools: tất cả pass')
