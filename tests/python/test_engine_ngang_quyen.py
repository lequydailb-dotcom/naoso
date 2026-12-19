"""Chống lỗi cũ quay lại: Naota là AI agentic ĐỔI ĐƯỢC BỘ NÃO, không phải một sản phẩm của Claude.

Test này sinh ra từ hai lỗi khách báo thật:

1. Một máy chưa từng cài Claude, đang dùng OpenRouter làm bộ não, vẫn bị banner đỏ báo bộ não
   claude mất đăng nhập treo mãi. Lý do: _engines nằm trong RAM và trước đây không ai dọn, nên đèn
   bật từ hồi Claude còn là Main Model không bao giờ tắt.

2. Hỏi Naota thì nó tự nói rằng thiếu Claude Code thì nó chỉ chat cho vui, không điều phối,
   không làm task được. Điều đó sai: từ bản 0.9, cả bốn provider API đều chạy qua _api_stream_mcp,
   có MCP Naota, tool file brain và skill; chỉ có lệnh máy (Bash) là của riêng hai engine CLI.
   Câu nói sai ấy đến từ chính system prompt và các nhãn kiểu "chat thuần" rải trên giao diện.

Chạy: .venv/Scripts/python.exe tests/python/test_engine_ngang_quyen.py
"""

import contextlib
import re

from _paths import ROOT, SERVER  # noqa: E402,F401  - nạp server/ vào sys.path

import config  # noqa: E402
import connect_health as health  # noqa: E402

failures = []


def check(name: str, condition: bool) -> None:
    print(f"{'PASS' if condition else 'FAIL'}: {name}")
    if not condition:
        failures.append(name)


# 1. Đèn báo bộ não chỉ tính những bộ não người dùng thật sự đang chọn.
REAL_READ_SETTINGS = config.read_settings


def use_models(main_provider, background_provider=None):
    """Make read_settings report this Main Model and, if given, this background model."""
    models = {'main': {'provider': main_provider, 'model': 'x'}}
    if background_provider is not None:
        models['auxiliary'] = {'provider': background_provider, 'model': 'y'}
    config.read_settings = lambda: {'model': models}


def lamps_for(main_provider, background_provider=None):
    use_models(main_provider, background_provider)
    return health.engines_in_use()


@contextlib.contextmanager
def counting_claude_probe(seen):
    real = health.probe_claude_credentials

    def probe(path=None):
        seen.append(1)
        return True, ''

    health.probe_claude_credentials = probe
    try:
        yield
    finally:
        health.probe_claude_credentials = real


try:
    check('Main = Claude Code → đèn claude được tính', lamps_for('anthropic-cli') == {'claude'})
    check(
        'Main = OpenRouter, việc nền để trống → KHÔNG có đèn nào',
        lamps_for('openrouter') == set(),
    )
    # Việc nền thôi không còn được soi đèn, kể cả khi đặt rõ là Claude. Việc nền có _FallbackChain
    # (Claude hỏng thì tự chạy bằng bộ não chat), nên "việc nền chưa đăng nhập" không còn có nghĩa
    # "Naota chưa dùng được". Thế mà banner lại đọc đúng nghĩa đen đó, và trong một ngày đã hai lần
    # báo oan cho máy đang dùng Main là Codex.
    check(
        'Việc nền đặt rõ là Claude → vẫn KHÔNG soi đèn (banner chỉ nói về Main Model)',
        lamps_for('openrouter', 'anthropic-cli') == set(),
    )
    check(
        'Main = ChatGPT → đèn codex; provider API không có đèn',
        lamps_for('openai-oauth', 'openrouter') == {'codex'},
    )
    check(
        'Cả hai đều là provider API → không đèn nào (API key sai thì lỗi ngay tại lượt chạy)',
        lamps_for('gemini', 'openai') == set(),
    )

    # Đúng chuyện của khách: đèn đỏ bật khi Claude còn là Main, sau đó chuyển sang OpenRouter.
    health._engines.clear()
    use_models('anthropic-cli')
    health._set_engine('claude', False, 'Hết phiên đăng nhập.', 'run')
    claude_lamp = health.engines_snapshot().get('claude', {})
    check('đèn đỏ hiện ra khi Claude đang là Main', claude_lamp.get('ok') is False)

    use_models('openrouter')
    check(
        'đổi sang OpenRouter → banner tắt NGAY, không chờ vòng quét 10 phút',
        health.engines_snapshot() == {},
    )
    check('đèn cũ vẫn còn trong RAM (snapshot chỉ lọc, chưa dọn)', 'claude' in health._engines)
    health.probe_engines()
    check(
        'probe_engines dọn hẳn đèn của bộ não không còn dùng',
        'claude' not in health._engines,
    )

    # Máy không dùng Claude thì lượt probe không được động tới file token trên máy.
    reads = []
    with counting_claude_probe(reads):
        use_models('openrouter')
        health.probe_engines()
        check('không dùng Claude → probe KHÔNG đọc credentials Claude', reads == [])
        use_models('anthropic-cli')
        health.probe_engines()
        check('dùng Claude → probe có đọc credentials', len(reads) == 1)
finally:
    config.read_settings = REAL_READ_SETTINGS
    health._engines.clear()


# 2. Không nơi nào được nói provider API chỉ chat, không có MCP.
def read(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


CLAUDE_MD = read('CLAUDE.md')
CONSOLE_JS = read('dashboard', 'console.js')
INDEX = read('dashboard', 'index.html')
MAIN_PY = read('server', 'main.py')
README = read('docs', 'i18n', 'vi', 'README.md')
DOC10 = read('docs', '10-models-va-engine.md')
DOC01 = read('docs', '01-bat-dau-thiet-lap.md')

# Chữ "chat thuần" chỉ còn được dùng khi kể lại rằng nhãn cũ đã sai. Trên giao diện và trong
# system prompt thì cấm hẳn, vì đó là nơi người dùng và cả Naota đọc để biết Naota làm được gì.
# CLAUDE.md giờ viết bằng tiếng Anh nên canh thêm cả biến thể tiếng Anh của cùng nhãn ấy.
SURFACES = {
    'system prompt (CLAUDE.md)': CLAUDE_MD,
    'dashboard/console.js': CONSOLE_JS,
    'dashboard/index.html': INDEX,
}
for where, text in SURFACES.items():
    for label, present in (
        ('chat thuần', 'chat thuần' in text),
        ('không MCP', 'không MCP' in text),
        ('chat-only', 'chat-only' in text.lower()),
    ):
        check(f'{where} không còn nhãn "{label}"', not present)

names_mcp_naota = re.search(r"""['"]MCP Naota['"]""", CONSOLE_JS) is not None
old_kind_label = re.search(
    r"""\w+\.kind === ['"]cli['"] \? ['"]MCP/skill['"] : ['"]chat['"]""", CONSOLE_JS
)
check(
    "nhãn kiểu của provider API là 'MCP Naota', không phải 'chat'",
    names_mcp_naota and old_kind_label is None,
)
vi_json = read('dashboard', 'i18n', 'vi.json')
# The Main Model box made way for the usage order (its top card is MAIN); every card still says
# what kind it is.
check(
    'thẻ trong thứ tự dùng vẫn ghi kiểu MCP Naota cho provider API',
    names_mcp_naota and '"models.h_order"' in vi_json,
)

# Có lần Gemini bị sót khỏi MCP_PROVIDERS, nên trang Kết nối báo sai là "chưa hỗ trợ gọi công cụ"
# trong khi _api_stream_mcp đã phục vụ nó rồi. Danh sách trên UI phải khớp danh sách thật ở server.
ui_match = re.search(r'const MCP_PROVIDERS = \[([^\]]*)\]', CONSOLE_JS)
check('tìm được MCP_PROVIDERS trên UI', ui_match is not None)
ui_names = set(re.findall(r"""['"]([^'"]+)['"]""", ui_match.group(1))) if ui_match else set()
# Đọc danh sách thật ở server chứ không chép tay thêm lần thứ ba. Bản cũ ghim cứng đúng năm cái
# tên, nên thêm một provider là đỏ dù mọi thứ vẫn đúng: hàng rào quay sang cản người sửa. Điều cần
# canh không phải "có đúng năm cái" mà là "UI khớp server". Danh sách ở hằng `_API_TOOL_PROVIDERS`
# (bản tạo ra hằng này cũng vá luôn chỗ thiếu `ollama-local` ở cả server lẫn UI).
server_match = re.search(r'_API_TOOL_PROVIDERS = \(([^)]*)\)', MAIN_PY)
check('đọc được danh sách provider có MCP ở server', server_match is not None)
server_names = set(re.findall(r'"([^"]+)"', server_match.group(1))) if server_match else set()
check(
    f'server cấp MCP cho mọi provider API (đang có: {sorted(server_names)})',
    server_names.issuperset({'openrouter', 'openai', 'anthropic-api', 'gemini', 'groq', 'ollama'}),
)
check(
    f'CANARY: UI liệt kê ĐÚNG danh sách của server + Claude Code '
    f'(UI: {sorted(ui_names)} | server: {sorted(server_names)})',
    ui_names == server_names.union({'anthropic-cli'}),
)

# System prompt: Naota phải tự biết mình thay được bộ não, và không được tự hạ thấp mình.
PROMPT_RULES = (
    ('system prompt gọi Naota là AI agentic đổi được bộ não', ('SWAPPABLE BRAIN',)),
    (
        'system prompt nói rõ MỌI bộ não dùng chung một bộ đồ nghề',
        ('EVERY brain gets the same toolkit',),
    ),
    ("system prompt cấm Naota tự nhận 'chỉ chat được'", ('can only chat', 'factually wrong')),
    ('system prompt nêu đúng khác biệt duy nhất là lệnh máy', ('shell commands',)),
)
for name, phrases in PROMPT_RULES:
    check(name, all(phrase in CLAUDE_MD for phrase in phrases))

# Tài liệu giới thiệu: điểm bán là "đổi được model", không phải "chạy trên Claude".
intro = README.split('## Naota là gì?')[0]
check('README mở đầu bằng AI agentic đổi được bộ não', 'đổi được bộ não' in intro)
check(
    'README nêu triết lý năng lực nằm ở Naota chứ không ở model',
    'năng lực nằm ở Naota, không nằm ở model' in README,
)
check(
    'doc Models nêu đổi model không mất chức năng',
    'đổi model KHÔNG làm Naota mất chức năng' in DOC10.replace('**', ''),
)
check('doc Models có cột riêng cho lệnh máy để nói rõ khác biệt', 'Chạy lệnh máy (Bash)' in DOC10)
check(
    'doc Bắt đầu nói rõ chọn provider nào cũng đủ chức năng',
    'Chọn cái nào cũng ra một Naota đủ chức năng' in DOC01,
)

if failures:
    raise SystemExit(f'\nFAIL - test_engine_ngang_quyen: {len(failures)} lỗi')
print('\nOK - test_engine_ngang_quyen: tất cả pass')
