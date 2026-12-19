"""Bots built on an Agent answer from the Google Docs and Sheets the owner linked to that Agent.

    python tests/run.py bot_linked_docs      (offline: an httpx.MockTransport plays Google)

Why this exists: a shop owner put a Google Sheets price list on the Agent and wrote "only answer from
the documents". The bot then said "chưa có thông tin" for every product, because the search that runs
before each turn looked only at the brain's .md and .txt files. The checks cover:

- link selection: only links the owner placed on the Agent (its link list or its text), only Google
  Docs and Sheets, never a link a customer pastes into the chat;
- the text we get back: Docs as Markdown without embedded base64 pictures, Sheets as every tab with
  the column headers repeated on each row, so a chunk taken from mid-tab still labels the price;
- failures: a private file becomes a "share it publicly" note for the owner, and a cached copy keeps
  serving while Google cannot be reached;
- delivery: linked text goes through the same keyword search as brain files, and two bots on one brain
  with different Agents never see each other's links.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import io
import os
import sys
import tempfile
import threading
import zipfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-bld-')

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import httpx  # noqa: E402

import bot_linked_docs as bld  # noqa: E402
import chatbot_grounding  # noqa: E402
import chatbot_runtime  # noqa: E402

failures = []


def report(label, passed):
    """Print one result line in the runner's ok/FAIL format and remember the failures."""
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


# ----- the fake Google files ---------------------------------------------------------------------

DOC_ID = '1DocAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'
SHEET_ID = '1SheetBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB'
PRIVATE_ID = '1PrivCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC'
GONE_ID = '1GoneDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD'
BIG_ID = '1BigEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEE'
HUGE_ID = '1HugeFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF'

DOCS = 'https://docs.google.com'
DOC_URL = f'{DOCS}/document/d/{DOC_ID}/edit?usp=sharing'
SHEET_URL = f'{DOCS}/spreadsheets/d/{SHEET_ID}/edit?usp=sharing'
SHEET_BARE = SHEET_URL.replace('?usp=sharing', '')
SHEET_TAB_URL = SHEET_BARE + '#gid=42'
PRIVATE_URL = f'{DOCS}/spreadsheets/d/{PRIVATE_ID}/edit'
BIG_URL = f'{DOCS}/spreadsheets/d/{BIG_ID}/edit'
HUGE_URL = f'{DOCS}/document/d/{HUGE_ID}/edit'

ODS_TYPE = 'application/vnd.oasis.opendocument.spreadsheet'
MD_TYPE = 'text/x-markdown; charset=utf-8'
ODF_NAMESPACES = {
    'office': 'urn:oasis:names:tc:opendocument:xmlns:office:1.0',
    'table': 'urn:oasis:names:tc:opendocument:xmlns:table:1.0',
    'text': 'urn:oasis:names:tc:opendocument:xmlns:text:1.0',
    'dc': 'http://purl.org/dc/elements/1.1/',
}
XML_HEAD = '<?xml version="1.0" encoding="UTF-8"?>'


def _xmlns(*prefixes):
    return ' '.join(f'xmlns:{prefix}="{ODF_NAMESPACES[prefix]}"' for prefix in prefixes)


def _ods_row(values):
    """One sheet row, closed the way Google closes it: a single cell repeated a thousand times."""
    cells = ''.join(
        f'<table:table-cell><text:p>{value}</text:p></table:table-cell>'
        if value
        else '<table:table-cell/>'
        for value in values
    )
    padding = '<table:table-cell table:number-columns-repeated="1000"/>'
    return f'<table:table-row>{cells}{padding}</table:table-row>'


def _ods_tab(name, rows):
    """A whole tab, ending with Google's block of 998 repeated empty rows."""
    empty_rows = (
        '<table:table-row table:number-rows-repeated="998">'
        '<table:table-cell table:number-columns-repeated="1024"/></table:table-row>'
    )
    body = ''.join(_ods_row(row) for row in rows) + empty_rows
    return f'<table:table table:name="{name}">{body}</table:table>'


def make_ods(tabs, title='Bảng giá shop'):
    """Zip a tiny spreadsheet shaped like Google's ODS export."""
    spreadsheet = ''.join(_ods_tab(name, rows) for name, rows in tabs)
    content_xml = (
        f'{XML_HEAD}<office:document-content {_xmlns("office", "table", "text")}>'
        f'<office:body><office:spreadsheet>{spreadsheet}</office:spreadsheet></office:body>'
        '</office:document-content>'
    )
    meta_xml = (
        f'{XML_HEAD}<office:document-meta {_xmlns("office", "dc")}>'
        f'<office:meta><dc:title>{title}</dc:title></office:meta></office:document-meta>'
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as package:
        package.writestr('mimetype', ODS_TYPE)
        package.writestr('content.xml', content_xml)
        package.writestr('meta.xml', meta_xml)
    return archive.getvalue()


PRODUCT_TAB = [
    ['Tên sản phẩm', 'Giá', 'Tồn kho'],
    ['Kìm cắt Stanley 8 inch', '185.000đ', '12'],
    ['Búa đinh Total 500g', '95.000đ', ''],
    ['Thước cuộn 5m', '45.000đ', '40'],
]
POLICY_TAB = [['Mục', 'Nội dung'], ['Bảo hành', 'Bảo hành 6 tháng cho dụng cụ điện']]
SHEET_ODS = make_ods([('Sản phẩm', PRODUCT_TAB), ('Chính sách', POLICY_TAB)])

# The leading U+FEFF is the byte-order mark Google puts in front of a Markdown export.
DOC_MD = (
    '\ufeff# Hướng dẫn tư vấn\n\n## Giờ mở cửa\n\nCửa hàng mở cửa từ 7 giờ sáng tới 9 giờ tối.\n\n'
    '![][image1]\n\n[image1]: <data:image/png;base64,' + 'A' * 5000 + '>\n'
)


def _long_price_list():
    header = ['Mã hàng', 'Tên sản phẩm', 'Quy cách', 'Giá bán lẻ', 'Ghi chú']
    items = [
        [
            f'SP{n:04d}',
            f'Sản phẩm số {n} loại thường dùng cho công trình',
            'Hộp 10 cái, màu ghi',
            f'{100 + n}.000đ',
            'Còn hàng, giao trong ngày ở nội thành',
        ]
        for n in range(1, 1501)
    ]
    last = ['SP9999', 'Máy khoan bê tông Bosch GBH cuối bảng', 'Cái', '2.450.000đ', '']
    return [header, *items, last]


BIG_ODS = make_ods([('Bảng giá', _long_price_list())])
HUGE_MD = '# Sổ tay\n\n' + ''.join(
    f'## Mục {n}\n\nNội dung mục {n} ' + 'chữ ' * 200 + '\n\n' for n in range(700)
)


# ----- the fake Google server --------------------------------------------------------------------

requested = []
google = {'offline': False}

# Export URL fragment -> where Google bounces the download to.
EXPORT_REDIRECTS = [
    (f'/document/d/{DOC_ID}/export?format=md', 'https://doc-0g.docstext.googleusercontent.com/doc'),
    (
        f'/spreadsheets/d/{SHEET_ID}/export?format=ods',
        'https://doc-08.sheets.googleusercontent.com/ods',
    ),
    (
        f'/spreadsheets/d/{SHEET_ID}/export?format=csv&gid=42',
        'https://doc-08.sheets.googleusercontent.com/csv',
    ),
]


def _answer(status, content_type=None, body=b'', location=None):
    headers = {}
    if content_type:
        headers['content-type'] = content_type
    if location:
        headers['location'] = location
    return httpx.Response(status, headers=headers, content=body)


def _download_host(path):
    """googleusercontent.com, where the real bytes are served after the redirect."""
    if path == '/doc':
        return _answer(200, MD_TYPE, DOC_MD.encode('utf-8'))
    if path == '/csv':
        return _answer(
            200, 'text/csv; charset=utf-8', 'Tên,Giá\nỐc vít M6,2.000đ\n'.encode('utf-8')
        )
    return _answer(200, ODS_TYPE, SHEET_ODS)


def fake_google(request: httpx.Request) -> httpx.Response:
    """Answer like Google does for a public, a private and a deleted file."""
    address = str(request.url)
    requested.append(address)
    if google['offline']:
        raise httpx.ConnectError('offline')
    if request.url.host.endswith('googleusercontent.com'):
        return _download_host(request.url.path)
    if request.url.host == 'accounts.google.com':
        return _answer(200, 'text/html', b'<html>Sign in</html>')
    if PRIVATE_ID in address:
        return _answer(302, location='https://accounts.google.com/ServiceLogin?continue=x')
    if GONE_ID in address:
        return _answer(404, 'text/html', b'<html>404</html>')
    for fragment, target in EXPORT_REDIRECTS:
        if fragment in address:
            return _answer(307, location=target)
    return _answer(500)


def fake_google_with_long_files(request: httpx.Request) -> httpx.Response:
    """The same server, plus a 1,500-row sheet and a document longer than MAX_TEXT."""
    address = str(request.url)
    if f'/spreadsheets/d/{BIG_ID}/export?format=ods' in address:
        return _answer(200, ODS_TYPE, BIG_ODS)
    if f'/document/d/{HUGE_ID}/export?format=md' in address:
        return _answer(200, MD_TYPE, HUGE_MD.encode('utf-8'))
    return fake_google(request)


def use_server(handler):
    bld._TRANSPORT = httpx.MockTransport(handler)


def push_cache_back(fields, seconds):
    """Make every cached copy look older by moving its timestamps into the past."""
    with bld._lock:
        for entry in bld._CACHE.values():
            for field in fields:
                entry[field] -= seconds


def wait_for_refresh():
    for worker in threading.enumerate():
        if worker.name == 'bot-linked-doc-refresh':
            worker.join(5)


# ----- 1. which links count ----------------------------------------------------------------------


def check_link_parsing():
    report(
        'parse: Google Docs link', bld.parse(DOC_URL) == {'kind': 'doc', 'id': DOC_ID, 'gid': ''}
    )
    report(
        'parse: Google Sheets link',
        bld.parse(SHEET_URL) == {'kind': 'sheet', 'id': SHEET_ID, 'gid': ''},
    )
    report('parse: a Sheets link to one tab keeps the tab', bld.parse(SHEET_TAB_URL)['gid'] == '42')
    switched_account = bld.parse(f'{DOCS}/document/u/1/d/{DOC_ID}/edit') or {}
    report('parse: account-switch form /u/1/d/ still parses', switched_account.get('id') == DOC_ID)
    published = f'{DOCS}/spreadsheets/d/e/2PACX-1vQabcdefghijklmnopqrstuvwxyz/pubhtml'
    report(
        'parse: published-to-web link is NOT read as a document id', bld.parse(published) is None
    )
    report(
        'parse: a look-alike host is not Google',
        bld.parse(f'https://docs.google.com.evil.io/document/d/{DOC_ID}') is None,
    )


def check_agent_links():
    agent_meta = {
        'assets': {
            'links': [
                {'id': 'a', 'url': SHEET_URL, 'label': 'Bảng giá', 'pinned': True, 'added_at': 2},
                {
                    'id': 'b',
                    'url': 'https://vi.wikipedia.org/wiki/Kim_khí',
                    'label': 'wiki',
                    'added_at': 1,
                },
            ]
        }
    }
    agent_text = '\n'.join(
        [
            'Tư vấn theo tài liệu.',
            f'Xem thêm hướng dẫn: {DOC_URL}.',
            f'Bảng giá: {SHEET_BARE}',
        ]
    )
    found = bld.links_of_agent(agent_meta, agent_text)
    urls = [item['url'] for item in found]
    report(
        'Agent links come first, with their label',
        found and found[0] == {'url': SHEET_URL, 'label': 'Bảng giá'},
    )
    report('a Google link written in the Agent text is read too', DOC_URL in urls)
    report('the same sheet linked twice is read once', sum(SHEET_ID in url for url in urls) == 1)
    report('non-Google links are not documents', not any('wikipedia' in url for url in urls))
    thirty_docs = ' '.join(f'{DOCS}/document/d/{n:0>30}/edit' for n in range(30))
    report('at most MAX_LINKS per Agent', len(bld.links_of_agent({}, thirty_docs)) == bld.MAX_LINKS)


# ----- 2. what a fetch returns -------------------------------------------------------------------


def expect_link_error(url, no_error_label, label, phrases):
    """A broken link must raise LinkError whose message tells the owner what to do."""
    try:
        bld.fetch(url)
    except bld.LinkError as err:
        report(label, any(phrase in str(err) for phrase in phrases))
    else:
        report(no_error_label, False)


def check_fetch():
    price_list = bld.fetch(SHEET_URL)
    text = price_list['text']
    report('sheet: every tab is read', '## Sản phẩm' in text and '## Chính sách' in text)
    report(
        'sheet: each row carries its column names',
        'Tên sản phẩm: Kìm cắt Stanley 8 inch; Giá: 185.000đ' in text,
    )
    report(
        "sheet: empty cells are skipped, not printed as 'Tồn kho: '",
        'Búa đinh Total 500g; Giá: 95.000đ\n' in text,
    )
    report("sheet: Google's thousand repeated empty cells/rows are not expanded", len(text) < 1000)
    report('sheet: spreadsheet title comes from the file', price_list['title'] == 'Bảng giá shop')

    single_tab = bld.fetch(SHEET_TAB_URL)['text']
    report(
        'sheet link to one tab reads that tab as CSV', 'Tên: Ốc vít M6; Giá: 2.000đ' in single_tab
    )

    guide = bld.fetch(DOC_URL)
    report('doc: Markdown kept, headings intact', '## Giờ mở cửa' in guide['text'])
    report(
        'doc: inline base64 images are dropped',
        'base64' not in guide['text'] and len(guide['text']) < 300,
    )
    report('doc: BOM stripped and first line is the title', guide['title'] == 'Hướng dẫn tư vấn')

    expect_link_error(
        PRIVATE_URL,
        'private file raises',
        'private file: owner is told to share it publicly',
        ('chưa chia sẻ công khai', 'not shared publicly'),
    )
    expect_link_error(
        f'{DOCS}/document/d/{GONE_ID}/edit',
        'deleted file raises',
        'deleted file: owner is told the link is wrong or gone',
        ('không có trên Google', 'not found on Google'),
    )


# ----- 3. cache and owner warnings ---------------------------------------------------------------


def check_cache_and_warnings():
    bld.clear_cache()
    requested.clear()
    pair = [{'url': SHEET_URL, 'label': 'Bảng giá'}, {'url': PRIVATE_URL, 'label': 'Kho nội bộ'}]
    first = bld.collect(pair)
    calls_after_first = len(requested)
    second = bld.collect(pair)
    report(
        'collect: the readable link becomes a document',
        [item['path'] for item in first['docs']] == ['Google Sheets: Bảng giá'],
    )
    warnings = first['warnings']
    report(
        'collect: the private link becomes ONE owner warning naming it',
        len(warnings) == 1
        and 'Kho nội bộ' in warnings[0]
        and any(phrase in warnings[0] for phrase in ('chưa chia sẻ', 'not shared')),
    )
    report(
        'collect: a second turn inside FRESH_S does not ask Google again',
        len(requested) == calls_after_first,
    )
    report('collect: the warning stays visible on the next turn', second['warnings'] == warnings)

    # The copy is past FRESH_S and Google is unreachable: the stale copy must keep answering.
    push_cache_back(('ok_at', 'err_at'), bld.FRESH_S + 1)
    google['offline'] = True
    bld.collect(pair)  # serves the stale copy and starts a refresh in the background
    wait_for_refresh()
    while_down = bld.collect(pair)
    google['offline'] = False

    # Google answers again: a failed refresh is retried after RETRY_ERR_S, not after FRESH_S.
    push_cache_back(('err_at',), bld.RETRY_ERR_S + 1)
    bld.collect(pair)
    wait_for_refresh()
    back_up = bld.collect(pair)
    report(
        "Google back: the sheet's warning clears after the retry",
        not any('Bảng giá' in note for note in back_up['warnings']),
    )
    report(
        'Google down: the old copy still answers',
        [item['path'] for item in while_down['docs']] == ['Google Sheets: Bảng giá'],
    )
    report(
        'Google down: the owner is told the bot uses the previous copy',
        any(
            'Bảng giá' in note
            and any(phrase in note for phrase in ('bản đọc được lần trước', 'last copy'))
            for note in while_down['warnings']
        ),
    )


# ----- 4. through the search and the bot runtime -------------------------------------------------

BRAIN = Path(tempfile.mkdtemp(prefix='naota-bld-brain-'))
PRICE_QUESTION = 'kìm cắt stanley giá bao nhiêu'


def search_brain(question, linked=None):
    """The pre-turn keyword search, with or without the Agent's linked documents."""
    if linked is None:
        return chatbot_grounding.thu_thap(BRAIN, question)
    return chatbot_grounding.thu_thap(BRAIN, question, 4, linked)


AGENT_FILES = {
    'cskh': (
        {'name': 'CSKH', 'assets': {'links': [{'id': 'x', 'url': SHEET_URL, 'label': 'Bảng giá'}]}},
        'Chỉ trả lời theo tài liệu.',
    ),
    'noi-bo': (
        {
            'name': 'Nội bộ',
            'assets': {'links': [{'id': 'y', 'url': PRIVATE_URL, 'label': 'Kho nội bộ'}]},
        },
        'Việc nội bộ.',
    ),
    'trong': ({'name': 'Trống'}, 'Không có link nào.'),
}


def ask_bot(agent_slug, message):
    """Run the runtime's document lookup for a bot whose Agent is `agent_slug`."""
    bot_id = 'bot-' + agent_slug
    config = {'id': bot_id, 'brain': 'b', 'agent': {'brain': 'b', 'slug': agent_slug}}
    return asyncio.run(chatbot_runtime._tra_tai_lieu(bot_id, config, message))


def check_search():
    (BRAIN / 'chinh-sach.md').write_text(
        '# Chính sách\n\n## Giao hàng\n\nNội thành giao trong 24 giờ.\n', encoding='utf-8'
    )
    linked = bld.collect([{'url': SHEET_URL, 'label': 'Bảng giá'}])['docs']
    plain = search_brain(PRICE_QUESTION)
    grounded = search_brain(PRICE_QUESTION, linked)
    report('CANARY: without the link the bot finds nothing (the reported bug)', not plain['co'])
    report(
        'with the link the price row is found', grounded['co'] and '185.000đ' in grounded['khoi']
    )
    report(
        'the source line names the Google file', grounded['nguon'][0] == 'Google Sheets: Bảng giá'
    )
    report(
        'customers typing without accents still hit the sheet',
        search_brain('kim cat stanley gia bao nhieu', linked)['co'],
    )
    report(
        'brain files still answer next to the linked file',
        search_brain('giao hàng nội thành mất bao lâu', linked)['nguon'][0] == 'chinh-sach.md',
    )
    report(
        "the plain brain index is untouched by another bot's links",
        not search_brain(PRICE_QUESTION)['co'],
    )


def check_runtime():
    chatbot_runtime._deps['brain_root'] = lambda brain: str(BRAIN)
    chatbot_runtime._deps['read_agent'] = lambda brain, slug: AGENT_FILES[slug]

    shop_bot = ask_bot('cskh', PRICE_QUESTION)
    report(
        'runtime: the bot of the Agent with the sheet answers from it',
        shop_bot['co'] and '185.000đ' in shop_bot['khoi'],
    )
    report('runtime: a readable link adds no warning', not shop_bot.get('canh_bao_link'))
    staff_bot = ask_bot('noi-bo', PRICE_QUESTION)
    report('runtime: another Agent on the same brain does NOT see that sheet', not staff_bot['co'])
    report(
        'runtime: its private link reaches the bot card as a warning',
        'Kho nội bộ' in (staff_bot.get('canh_bao_link') or ''),
    )

    requested.clear()
    pasted = SHEET_URL.replace(SHEET_ID, 'X' * 44)
    empty_bot = ask_bot('trong', f'giá trong file này bao nhiêu {pasted}')
    report(
        'SECURITY: a link the CUSTOMER types is never fetched',
        requested == [] and not empty_bot['co'],
    )


# ----- 5. long files -----------------------------------------------------------------------------


def with_row_cap(cap, probe):
    """Run `probe` while bld.MAX_ROWS is `cap`, then put the real cap back."""
    real_cap = bld.MAX_ROWS
    bld.MAX_ROWS = cap
    try:
        return probe()
    finally:
        bld.MAX_ROWS = real_cap


def check_long_files():
    use_server(fake_google_with_long_files)
    long_sheet = bld.fetch(BIG_URL)
    report(
        'CANARY the long price list is longer than the old 120,000 cap',
        len(long_sheet['text']) > 200_000,
    )
    report(
        'a ~1,500-row price list is read to its last row',
        '2.450.000đ' in long_sheet['text'] and not long_sheet['truncated'],
    )

    bld.clear_cache()
    whole = bld.collect([{'url': BIG_URL, 'label': 'Bảng giá lớn'}])
    report('a file read whole adds no warning', whole['warnings'] == [] and len(whole['docs']) == 1)
    hit = search_brain('máy khoan bê tông bosch giá bao nhiêu', whole['docs'])
    report(
        'the last row of the long sheet is found by the search',
        hit['co'] and '2.450.000đ' in hit['khoi'],
    )
    report(
        'the text put into one prompt keeps its budget',
        len(hit['khoi']) <= chatbot_grounding.NGAN_SACH + 500,
    )

    cut = bld.collect([{'url': HUGE_URL, 'label': 'Sổ tay'}])
    report(
        'a document past the cap is cut at MAX_TEXT', len(cut['docs'][0]['text']) == bld.MAX_TEXT
    )
    report(
        '...and the owner is told on the bot card, naming it',
        len(cut['warnings']) == 1
        and 'Sổ tay' in cut['warnings'][0]
        and any(phrase in cut['warnings'][0] for phrase in ('dài quá', 'too long')),
    )

    report(
        'rows past MAX_ROWS in a tab count as a cut',
        with_row_cap(3, lambda: bld._ods_tables(SHEET_ODS)[2]) is True,
    )
    report(
        "Google's empty padding rows after the last row are not a cut",
        with_row_cap(4, lambda: bld._ods_tables(SHEET_ODS)[2]) is False,
    )
    report(
        'a one-tab CSV past MAX_ROWS counts as a cut',
        with_row_cap(1, lambda: bld._csv_rows('A,B\nx,1\ny,2\n'.encode())[1]) is True,
    )


def main():
    use_server(fake_google)
    check_link_parsing()
    check_agent_links()
    check_fetch()
    check_cache_and_warnings()
    check_search()
    check_runtime()
    check_long_files()
    print()
    if failures:
        print(f'ĐỎ {len(failures)} mục: ' + ', '.join(failures))
        sys.exit(1)
    print('Tất cả xanh.')


if __name__ == '__main__':
    main()
