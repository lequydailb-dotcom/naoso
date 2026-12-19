"""Độ sâu suy nghĩ (effort): thêm nấc mới mà không bao giờ gửi một giá trị API không nhận.

Chạy: python tests/python/test_do_sau_suy_nghi.py   (không cần pytest, không đụng mạng)

Bối cảnh: Naota từng chỉ có off/low/medium/high, còn Claude Code đi tới tận Ultra, nên đã thêm
hai nấc xhigh và ultra.

Rủi ro số một: mức này đi thẳng vào payload gửi nhà cung cấp. API kiểu OpenAI chỉ nhận
low|medium|high, gửi "ultra" là bị 400 và mất trọn lượt chat. Vì vậy mọi chỗ gửi phải qua một
hàm dịch mức của Naota sang giá trị API an toàn.

Rủi ro số hai: đường lưu cài đặt và đường đọc cài đặt từng có hai danh sách nấc riêng. Chỉ sửa
một bên là giao diện cho chọn nấc mới còn server âm thầm hạ về "off" (lỗi này đã gặp thật trên
trình duyệt).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - nạp server/ vào sys.path
import re
import time

import engine

LEVELS = engine.REASONING_LEVELS
ON_LEVELS = LEVELS[1:]
failures = []


def check(name, passed, extra=''):
    tail = f'  [{extra}]' if extra and not passed else ''
    print(f"{'ok  ' if passed else 'FAIL'} {name}{tail}")
    if not passed:
        failures.append(name)


def read_source(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


# 1. Thứ tự các nấc.
check(
    'có 6 nấc, đúng thứ tự nhẹ -> nặng',
    LEVELS == ('off', 'low', 'medium', 'high', 'xhigh', 'ultra'),
    LEVELS,
)

# 2. Giá trị gửi lên API kiểu OpenAI luôn nằm trong ba mức nó nhận.
OPENAI_EFFORTS = {'low', 'medium', 'high'}
for level in LEVELS:
    sent = engine.api_effort(level)
    check(f'nấc {level} -> effort API hợp lệ', sent in OPENAI_EFFORTS, sent)
for top in ('ultra', 'xhigh'):
    check(f"CANARY: nấc '{top}' quy về 'high' khi gửi API", engine.api_effort(top) == 'high')
check('giá trị rác cũng ra effort hợp lệ', engine.api_effort('bay-ba') in OPENAI_EFFORTS)
check('None cũng ra effort hợp lệ', engine.api_effort(None) in OPENAI_EFFORTS)
check(
    'ba nấc dưới giữ nguyên nghĩa',
    all(engine.api_effort(level) == level for level in ('low', 'medium', 'high')),
)

# 3. Không chỗ nào trong engine.py được nhét biến `reasoning` thô vào payload. Đây là phép kiểm
# đáng giá nhất: chỉ một chỗ gửi thẳng thôi là nấc mới lại ăn 400.
ENGINE_SRC = read_source('server', 'engine.py')
raw_assign = re.findall(r'\["reasoning(?:_effort)?"\]\s*=\s*reasoning\b', ENGINE_SRC)
check('CANARY: không còn chỗ nào gửi thẳng biến reasoning lên API', not raw_assign, raw_assign)
raw_dict = re.findall(r'\{"effort":\s*reasoning\}', ENGINE_SRC)
check('CANARY: không còn {"effort": reasoning} thô', not raw_dict, raw_dict)
translated = len(re.findall(r'api_effort\(reasoning\)', ENGINE_SRC))
check('có ít nhất 6 chỗ đã đi qua api_effort', translated >= 6, translated)

# 4. Anthropic, model đời cũ: các nấc bật phải ra ngân sách token khác nhau thật.
budget = {
    level: engine._anthropic_reasoning('claude-haiku-4-5', level)['thinking']['budget_tokens']
    for level in ON_LEVELS
}
amounts = list(budget.values())
check(
    'budget token tăng dần theo nấc',
    amounts == sorted(amounts) and len(set(amounts)) == 5,
    budget,
)
check(
    'CANARY: xhigh và ultra KHÔNG cùng budget (nếu bằng nhau thì nấc mới chỉ là nhãn suông)',
    budget['xhigh'] != budget['ultra'],
    budget,
)

# Messages API của Anthropic có thang riêng, rộng hơn: low|medium|high|xhigh|max. Nếu dùng
# luôn `api_effort` (bảng dành cho nhà kiểu OpenAI) thì ba nấc trên cùng của Naota bị ép về
# "high": người dùng chọn "Tối đa" mà chẳng có gì khác, cũng không báo lỗi gì.
ANTHROPIC_EFFORTS = {'low', 'medium', 'high', 'xhigh', 'max'}


def anthropic_effort(model, level):
    return engine._anthropic_reasoning(model, level)['output_config']['effort']


EFFORT_MODELS = (
    'claude-opus-4-8',
    'claude-opus-5',
    'claude-sonnet-5',
    'claude-fable-5-1',
    'claude-sonnet-4-6',
    'claude-opus-4-5',
)
for model in EFFORT_MODELS:
    for level in ON_LEVELS:
        value = anthropic_effort(model, level)
        check(f'{model} nấc {level} -> effort Anthropic hợp lệ', value in ANTHROPIC_EFFORTS, value)


def top_two(model):
    return anthropic_effort(model, 'xhigh'), anthropic_effort(model, 'ultra')


check(
    "CANARY: không bao giờ gửi tên nấc RIÊNG của Naota ('ultra') lên Anthropic",
    'ultra' not in {anthropic_effort(m, 'ultra') for m in ('claude-opus-5', 'claude-sonnet-4-6')},
)
check(
    "CANARY: model đời mới thì xhigh và ultra khác 'high' THẬT, không phải nhãn suông",
    top_two('claude-opus-5') == ('xhigh', 'max'),
)
check(
    "model 4.6 chưa có 'xhigh' thì hạ về 'high', nhưng 'max' thì vẫn có",
    top_two('claude-sonnet-4-6') == ('high', 'max'),
)
check(
    "Opus 4.5 chỉ có ba nấc nên hai nấc trên cùng đều về 'high'",
    top_two('claude-opus-4-5') == ('high', 'high'),
)
check(
    'nấc off -> không gửi thinking gì cả',
    engine._anthropic_reasoning('claude-opus-4-8', 'off') == {},
)

# 5. Đường lưu và đường đọc cài đặt phải cùng tra một danh sách nấc.
MAIN_SRC = read_source('server', 'main.py')
save_rule = r'mcfg\["reasoning"\]\s*=\s*level if level in engine\.REASONING_LEVELS'
read_rule = r'if (?:picked|chosen) (?:not )?in engine\.REASONING_LEVELS'
check('CANARY: đường lưu dùng engine.REASONING_LEVELS', bool(re.search(save_rule, MAIN_SRC)))
check('CANARY: đường đọc dùng engine.REASONING_LEVELS', bool(re.search(read_rule, MAIN_SRC)))
check(
    "không còn whitelist chép tay ('off','low','medium','high')",
    MAIN_SRC.find('("off", "low", "medium", "high")') == -1,
)

# 6. Claude Code CLI: mỗi nấc bật có một từ khoá, và từ khoá mạnh dần.
import main as srv  # noqa: E402

keywords = dict(zip(ON_LEVELS, map(srv._CLI_THINK_KW.get, ON_LEVELS)))
check('mọi nấc bật đều có từ khoá cho Claude Code', all(keywords.values()), keywords)
check(
    'từ khoá leo thang think -> ultrathink',
    (keywords['low'], keywords['high'], keywords['ultra'])
    == ('think', 'think harder', 'ultrathink'),
    keywords,
)
check('nấc off giữ nguyên câu hỏi, không chèn gì', srv._cli_think('off', 'xin chào') == 'xin chào')
check('nấc bật thì có chèn gợi ý', 'ultrathink' in srv._cli_think('ultra', 'xin chào'))

# 6b. Claude Code CLI chạy bằng cờ `--effort`; từ khoá chỉ còn là đường lui.
# Bảng từ khoá phía trên dùng chung `ultrathink` cho cả xhigh lẫn ultra, nghĩa là "Rất cao" và
# "Tối đa" thực ra như nhau. Thang của cờ `--effort` (low|medium|high|xhigh|max) khớp từng nấc
# với Naota, nên chọn nấc nào thì CLI nhận đúng nấc ấy.
cli_effort = srv._CLI_EFFORT
check(
    'CANARY: bảng từ khoá cũ ĐÚNG LÀ có hai nấc trùng nhau (lý do phải đổi sang cờ)',
    srv._CLI_THINK_KW['xhigh'] == srv._CLI_THINK_KW['ultra'],
)
check(
    'bảng cờ effort phủ đủ mọi nấc bật',
    all(map(cli_effort.get, ON_LEVELS)),
    cli_effort,
)
check(
    'CANARY: sang cờ thì hai nấc trên cùng KHÁC nhau thật',
    cli_effort['xhigh'] != cli_effort['ultra'],
)
check(
    "nấc trên cùng của Naota ('ultra') dịch sang tên của Claude Code ('max')",
    cli_effort['ultra'] == 'max',
)
check('CANARY: không gửi tên nấc riêng của Naota cho CLI', 'ultra' not in cli_effort.values())
CLI_EFFORTS = {'low', 'medium', 'high', 'xhigh', 'max'}
check(
    'mọi giá trị gửi cho `claude --effort` đều nằm trong thang CLI nhận',
    set(cli_effort.values()).issubset(CLI_EFFORTS),
    cli_effort,
)


class FakeEngine:
    """Just the knobs the depth helpers set: an effort flag, extra -c config and the model."""

    def __init__(self, model=''):
        self.model = model
        self.effort, self.extra_config = None, []


real_flag_probe = srv.claude_cli.co_co
try:
    # CLI mới: đặt cờ và để nguyên lời người dùng. Làm cả hai một lúc vừa tốn token vừa đẩy model
    # lên một mức khác mức đã chọn.
    srv.claude_cli.co_co = lambda *args, **kwargs: True
    eng = FakeEngine()
    message = srv._cli_do_sau(eng, 'ultra', 'xin chào')
    check('CLI có --effort: đặt đúng mức', eng.effort == 'max', eng.effort)
    check('CLI có --effort: KHÔNG chèn từ khoá vào prompt nữa', message == 'xin chào', message)
    eng = FakeEngine()
    check(
        'nấc off thì không đặt effort gì cả',
        srv._cli_do_sau(eng, 'off', 'xin chào') == 'xin chào' and eng.effort is None,
    )

    # CLI cũ không biết cờ này (gặp cờ lạ là thoát với "unknown option" và hỏng lượt), nên quay về
    # từ khoá như trước: kém chính xác hơn nhưng vẫn còn tính năng.
    srv.claude_cli.co_co = lambda *args, **kwargs: False
    eng = FakeEngine()
    message = srv._cli_do_sau(eng, 'ultra', 'xin chào')
    check('CANARY: CLI cũ thì KHÔNG đặt cờ', eng.effort is None)
    check('CLI cũ vẫn còn đường dự phòng bằng từ khoá', 'ultrathink' in message)
finally:
    srv.claude_cli.co_co = real_flag_probe

# 6c. Codex, Grok Build, Antigravity: mỗi engine một nút chỉnh thật, không dùng từ khoá của Claude.
# Trước đây cả ba nhận độ sâu qua chính bảng từ khoá của Claude Code: Naota gắn "ultrathink" vào
# cuối câu hỏi rồi gửi cho Grok hay Gemini, những model không hiểu chữ đó. Không lỗi, không cảnh
# báo, chỉ là vô tác dụng.
import antigravity_cli  # noqa: E402
import codex_models  # noqa: E402
import grok_cli  # noqa: E402

# Codex: mức gửi đi lấy từ thang mà Codex khai cho đúng model đó.
codex_models._EFFORTS['gpt-5.5-gia'] = ['minimal', 'low', 'medium', 'high', 'xhigh']
codex_models._EFFORTS['hep-gia'] = ['low', 'high']


def codex_run(model, level):
    eng = FakeEngine(model)
    return eng, srv._codex_do_sau(eng, level, 'hỏi')


eng, message = codex_run('gpt-5.5-gia', 'medium')
check(
    'Codex: đặt -c model_reasoning_effort theo mức đã chọn',
    message == 'hỏi' and eng.extra_config == ['model_reasoning_effort=medium'],
    eng.extra_config,
)
eng, _ = codex_run('gpt-5.5-gia', 'ultra')
check(
    "CANARY: nấc trên cùng ra nấc CAO NHẤT model có, không phải 'ultra'",
    eng.extra_config == ['model_reasoning_effort=xhigh'],
    eng.extra_config,
)
eng, _ = codex_run('hep-gia', 'medium')
check(
    'model thang hẹp thì LÙI xuống nấc thấp hơn, không tự tiến lên',
    eng.extra_config == ['model_reasoning_effort=low'],
    eng.extra_config,
)
check(
    'CANARY: mọi mức gửi cho Codex đều nằm trong thang model tự khai',
    {codex_models.muc_cho('hep-gia', level) for level in LEVELS} <= {'', 'low', 'high'},
)
eng, message = codex_run('chua-hoi-bao-gio', 'ultra')
check(
    'chưa biết thang của model thì KHÔNG truyền gì, rơi về câu nhắc',
    eng.extra_config == [] and message != 'hỏi',
    eng.extra_config,
)
eng, message = codex_run('chua-hoi-bao-gio', 'medium')
check(
    'chưa biết thang mà chọn medium thì VẪN truyền medium (bot nền sau khởi động lại)',
    message == 'hỏi' and eng.extra_config == ['model_reasoning_effort=medium'],
    eng.extra_config,
)
eng, _ = codex_run('hep-gia', 'medium')
check(
    'đã biết thang thì vẫn theo thang, không dùng nấc phổ thông',
    eng.extra_config == ['model_reasoning_effort=low'],
    eng.extra_config,
)
eng, message = codex_run('gpt-5.5-gia', 'off')
check('nấc off thì không đặt gì cả', message == 'hỏi' and eng.extra_config == [])

# Grok Build và Antigravity: chỉ đặt cờ khi chính `--help` của CLI khai cả cờ lẫn giá trị.
HELP_WITH_EFFORT = 'Usage: x\n  --effort <level>   low, medium, high, xhigh\n  --model <m>\n'
HELP_WITHOUT_EFFORT = 'Usage: x\n  --model <m>\n'
grok_cli.find_grok_cli = lambda: 'gia'
antigravity_cli.find_antigravity_cli = lambda: 'gia'


def fake_help(module, text):
    module._HELP_CACHE.update(path='gia', text=text, ts=time.time())


def other_cli_run(module, level, model=''):
    eng = FakeEngine(model)
    return eng, srv._cli_do_sau_khac(eng, module, level, 'hỏi')


for module, label in ((grok_cli, 'Grok'), (antigravity_cli, 'Antigravity')):
    fake_help(module, HELP_WITH_EFFORT)
    eng, message = other_cli_run(module, 'xhigh')
    check(
        f'{label}: CLI khai cờ thì đặt cờ, prompt giữ nguyên văn',
        message == 'hỏi' and eng.effort == 'xhigh',
        eng.effort,
    )
    eng, _ = other_cli_run(module, 'ultra')
    check(
        f'CANARY: {label} nấc trên cùng LÙI xuống nấc CLI có, không rơi thẳng về prompt',
        eng.effort == 'xhigh',
        eng.effort,
    )
    eng, message = other_cli_run(module, 'off')
    check(f'{label}: nấc off không đặt gì', message == 'hỏi' and eng.effort is None)
    # CLI không khai cờ thì không được đoán đại một giá trị, kẻo hỏng nguyên lượt chat.
    fake_help(module, HELP_WITHOUT_EFFORT)
    eng, message = other_cli_run(module, 'ultra')
    check(f'CANARY: {label} CLI không khai cờ thì KHÔNG truyền gì', eng.effort is None)
    check(
        f'{label}: rơi về câu nhắc, và câu đó KHÔNG chứa từ khoá của Claude Code',
        message != 'hỏi' and not any(word in message for word in ('ultrathink', 'think hard')),
        message,
    )
    check(f'{label}: cờ lạ giá trị không khai cũng không truyền', module.co_effort('max') == [])

# 6d. Antigravity: model đã ghi sẵn mức nghĩ trong tên thì không được kèm `--effort`.
# Lỗi gặp thật: chọn `gemini-3.8-flash-medium` cùng độ sâu "Cao" thì lượt nào cũng chết ngay,
# không trả về chữ nào, CLI báo rằng `--model gemini-3.8-flash-medium` xung đột với
# `--effort=high`. Cờ là thật và `--help` cũng khai giá trị "high", nên `co_effort` vẫn cho qua;
# chỗ sai là ghép một cờ hợp lệ với model đã khoá sẵn mức nghĩ. Phép kiểm dưới đây canh đúng chỗ ấy.
fake_help(antigravity_cli, HELP_WITH_EFFORT)
eng, message = other_cli_run(antigravity_cli, 'high', 'gemini-3.8-flash-medium')
check(
    'CANARY: model đuôi -medium/-high thì TUYỆT ĐỐI không đặt effort (CLI thoát mã 1)',
    eng.effort is None,
    eng.effort,
)
# The depth already comes from the model name. The old fallback still added the "think it
# through" nudge, tripling thinking tokens and doubling the wait for the first word.
check(
    'a model with its depth in its name gets the message untouched, no extra nudge',
    message == 'hỏi',
    message,
)
eng, _ = other_cli_run(antigravity_cli, 'high', 'claude-sonnet-4-6')
check(
    'model KHÔNG khoá thì vẫn đặt cờ như cũ (đừng vá quá tay)',
    eng.effort == 'high',
    eng.effort,
)
LOCKED_NAMES = {
    'gemini-3.8-flash-medium': True,
    'gemini-3.6-flash-high': True,
    'gemini-3-pro-low': True,
    'claude-sonnet-4-6': False,
    'gemini-3-pro': False,
    '': False,
}
for model, locked in LOCKED_NAMES.items():
    check(
        f'model_khoa_effort({model!r}) == {locked}',
        antigravity_cli.model_khoa_effort(model) is locked,
    )

nudges = srv._GOI_SUY_NGHI
check('mọi nấc bật đều có câu nhắc trung tính', all(map(nudges.get, ON_LEVELS)), nudges)
all_nudges = ' '.join(nudges.values())
check(
    'CANARY: câu nhắc trung tính không mượn từ khoá của Claude Code',
    all(word not in all_nudges for word in srv._CLI_THINK_KW.values()),
    nudges,
)
check('nấc off không có câu nhắc', srv._nhac_suy_nghi('off', 'hỏi') == 'hỏi')

# Bảng từ khoá của Claude Code chỉ được dùng bên trong `_cli_do_sau`, tức đường lui của chính
# Claude Code. Thấy nó được gọi ở chỗ khác là có engine khác lại nhận nhầm từ khoá của Claude.
fallback_body = MAIN_SRC.split('def _cli_do_sau(', 1)[1].split('\ndef ', 1)[0]
calls_everywhere = len(re.findall(r'(?<!def )_cli_think\(', MAIN_SRC))
calls_in_fallback = fallback_body.count('_cli_think(')
check(
    'CANARY: chỉ đường lui của Claude Code còn gọi bảng từ khoá đó',
    0 < calls_everywhere == calls_in_fallback,
    (calls_everywhere, calls_in_fallback),
)

# 7. Đọc mức từ cấu hình. A missing or unknown level now means the default, "high", not "off".
for name, config, expected in (
    ('an unknown level falls back to the default (high)', {'reasoning': 'bay-ba'}, 'high'),
    ('nấc mới KHÔNG bị hạ về off', {'reasoning': 'ultra'}, 'ultra'),
    ('no config -> high', {}, 'high'),
    ('config None -> high', None, 'high'),
    ('off chosen explicitly stays off', {'reasoning': 'off'}, 'off'),
):
    check(name, srv._reasoning_level(config) == expected)

# 8. Giao diện phải biết đủ các nấc của server. The Effort chips on the Models page mount the
# composer's slider, so on that page the slider file is the one that owns the scale.
for where, label in (
    (('dashboard', 'model-picker.js'), 'thanh chat'),
    (('dashboard', 'effort-slider.js'), 'trang Models (thanh trượt Effort)'),
):
    script = read_source(*where)
    missing = [lv for lv in LEVELS if f'"{lv}"' not in script and f"'{lv}'" not in script]
    check(f'{label} có đủ mọi nấc của server', not missing, missing)

if failures:
    print(f"\nFAIL - test_do_sau_suy_nghi: {len(failures)} lỗi: {', '.join(failures)}")
    raise SystemExit(1)
print('\nOK - test_do_sau_suy_nghi: tất cả pass')
