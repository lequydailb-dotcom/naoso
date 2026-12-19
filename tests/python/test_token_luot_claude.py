"""Fewer tokens per chat turn on Claude Code.

Run with `python tests/run.py token_luot_claude`.

Measured for real (Claude Code as the brain, the brain inside the repo as in an ordinary install):
a plain "chào em" cost 60,808 tokens. Three things are pinned here:
  1. The repo's CLAUDE.md IS the Naota prompt, already attached with --append-system-prompt-file.
     Claude Code walks up from the cwd and loads it a second time (about 12,300 tokens).
     `claudeMdExcludes` removes exactly that file.
  2. Claude Code keeps the FIRST turn's system prompt when a session resumes, so the clock in it
     freezes (measured: asked at 08:53, Naota answered 08:51). A resumed turn puts the send time at
     the top of the prompt.
  3. The engine reports the tokens that were only re-read from cache (`tokens_cache_read`). The
     chat once showed the new-token count under each answer; that number has since left the chat
     (see the Usage page).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import datetime
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tokluot-'))
import context_compiler  # noqa: E402
import fast_mode  # noqa: E402
import main  # noqa: E402
import claude_cli  # noqa: E402

fails = []
NAOTA_PROMPT = (ROOT / 'CLAUDE.md').resolve()


def check(name, cond, extra=''):
    shown = ('  [' + str(extra) + ']') if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


def settings_of(engine):
    return json.loads(engine._options().settings)


def built_settings(existing=None):
    raw = (
        claude_cli.naota_claude_settings()
        if existing is None
        else claude_cli.naota_claude_settings(existing)
    )
    return json.loads(raw)


def under_repo(path):
    return path.replace('\\', '/').startswith(str(ROOT).replace('\\', '/'))


# ---- 1. Naota's CLAUDE.md is not loaded twice ----
# claude_sdk_engine.py is hash-pinned by the native audit evidence, so the change lives in the
# factory claude_cli.claude_engine (every Claude engine is built there) and in main._cli_fast (chat
# turns).
chat_engine = claude_cli.claude_engine(tag='chat')
plain = settings_of(chat_engine)
excluded = plain.get('claudeMdExcludes', [])
check('settings loại đúng CLAUDE.md của repo (prompt Naota)', str(NAOTA_PROMPT) in excluded, plain)
check(
    'chỉ loại MỘT file đó, không loại CLAUDE.md của người dùng hay của brain',
    {os.path.basename(p) for p in plain['claudeMdExcludes']} == {'CLAUDE.md'}
    and all(under_repo(p) for p in plain['claudeMdExcludes']),
    plain['claudeMdExcludes'],
)
check(
    'main.CLAUDE_MD_PATH trỏ cùng file đã loại (đổi chỗ prompt thì phải đổi cả hai)',
    main.CLAUDE_MD_PATH.resolve() == NAOTA_PROMPT,
)
check('vẫn giữ fastMode false mặc định', plain.get('fastMode') is False, plain)
fast_token = fast_mode.use(True)
chat_engine.model = 'claude-opus-5-5'
main._cli_fast(chat_engine)
fast_mode.CURRENT.reset(fast_token)
fast = settings_of(chat_engine)
check(
    'chế độ nhanh vẫn đi cùng danh sách loại',
    fast.get('fastMode') is True and str(NAOTA_PROMPT) in fast.get('claudeMdExcludes', []),
    fast,
)
locked_loop = claude_cli.claude_engine(tag='loop', allowed_tools=['Read'])
check(
    'lượt nền khoá quyền cũng loại (cùng cwd brain trong repo)',
    str(NAOTA_PROMPT) in settings_of(locked_loop).get('claudeMdExcludes', []),
)
kept_first = built_settings('{"claudeMdExcludes": ["/x/CLAUDE.md"]}')['claudeMdExcludes'][0]
twice = built_settings(claude_cli.naota_claude_settings())['claudeMdExcludes']
check(
    'danh sách loại sẵn có được giữ, không trùng',
    kept_first == '/x/CLAUDE.md' and len(twice) == len(built_settings()['claudeMdExcludes']),
)
check('settings hỏng thì vẫn ra JSON hợp lệ', built_settings('{hỏng').get('fastMode') is False)
# Native compaction window: by default a 1M model measured effectiveWindow=980000, and 180000 with
# autoCompactWindow=200000 (it must be a number: the string "200k" is ignored in settings).
check(
    'every Claude run compacts natively near 200k', plain.get('autoCompactWindow') == 200_000, plain
)
check('...also with fast mode on', fast.get('autoCompactWindow') == 200_000, fast)
for setting, expected in (
    ('auto', None),
    ('150k', 150_000),
    ('50000', 100_000),
    ('5000000', 1_000_000),
    ('rác', 200_000),
):
    os.environ['NAOTA_CLAUDE_COMPACT_WINDOW'] = setting
    window = built_settings().get('autoCompactWindow')
    check(f'NAOTA_CLAUDE_COMPACT_WINDOW={setting} -> {expected}', window == expected, window)
os.environ.pop('NAOTA_CLAUDE_COMPACT_WINDOW', None)

# ---- 2. The send time on a resumed turn ----
vn_time = datetime.timezone(datetime.timedelta(hours=7))
sent_at = datetime.datetime(2026, 10, 27, 8, 53, tzinfo=vn_time)
clock_line = context_compiler.dong_ho_ngan(now=sent_at, lang='vi')
check(
    'dòng giờ có giờ:phút, thứ, ngày',
    all(part in clock_line for part in ('08:53', 'Thứ Ba', '27/10/2026')),
    clock_line,
)
check(
    'dòng giờ ngắn (nằm lại trong lịch sử phiên, mỗi lượt một dòng)',
    len(clock_line) < 90,
    len(clock_line),
)
check(
    'tiếng Anh có nhãn tiếng Anh',
    'sent at' in context_compiler.dong_ho_ngan(now=sent_at, lang='en'),
)


class SessionHolder:
    def __init__(self, session_id):
        self.session_id = session_id


resumed = main._gio_luot_noi_mach(SessionHolder('abc'), 'mấy giờ rồi', 'vi')
check(
    'nối phiên: giờ gửi tin đứng đầu, câu người dùng giữ nguyên ở sau',
    resumed.startswith('[') and resumed.endswith('\nmấy giờ rồi'),
    resumed,
)
check(
    'phiên mới: không gắn (system prompt vừa dựng đã có giờ đúng)',
    main._gio_luot_noi_mach(SessionHolder(None), 'mấy giờ rồi', 'vi') == 'mấy giờ rồi',
)
MAIN_SOURCE = (SERVER / 'main.py').read_text(encoding='utf-8')
check(
    'lượt dashboard và lượt Telegram trên Claude Code đều gắn giờ',
    MAIN_SOURCE.count('_gio_luot_noi_mach(cli, _cli_do_sau(cli, turn.reasoning,') == 1
    and MAIN_SOURCE.count('_gio_luot_noi_mach(cli, _cli_do_sau(cli, t.reasoning,') == 1,
)

# ---- 3. Cache-read tokens reported on their own ----
frame = main._ctx_frame(None, 60808, 13357)
check(
    'khung chat nhận ctx_cache',
    frame.get('ctx_in') == 60808 and frame.get('ctx_cache') == 13357,
    frame,
)
no_cache = main._ctx_frame(None, 500)
check('không có cache thì không thêm khoá', 'ctx_cache' not in no_cache, no_cache)
check('cache không bao giờ vượt tổng', main._ctx_frame(None, 100, 999).get('ctx_cache') == 100)
check(
    'mọi khung kết thúc lượt chat mang theo cache',
    '_ctx_frame(self.trace, self.tokens_in, self.tokens_cached)' in MAIN_SOURCE
    and MAIN_SOURCE.count('t.respond(') + MAIN_SOURCE.count('**t.usage_fields()') >= 10
    and '_ctx_frame(runtime_trace, _ctx_in)' not in MAIN_SOURCE,
)
# The Claude Code engine: map_message is wrapped from outside (like plan_limits) and runs here on
# the SDK's REAL ResultMessage.
import claude_sdk_engine as ENG  # noqa: E402
from claude_agent_sdk import ResultMessage  # noqa: E402


def wrapper_depth():
    layers, fn = 0, ENG.map_message
    while fn is not None:
        layers += 1
        fn = getattr(fn, '__wrapped__', None)
    return layers


claude_cli.claude_engine(tag='chat')
depth_once = wrapper_depth()
claude_cli.claude_engine(tag='chat')
# 5 layers: the original, streamed text, full thread (claude_thread_full), cache count, plan meter.
check(
    'dựng engine nhiều lần không chồng thêm lớp bọc',
    wrapper_depth() == depth_once == 5,
    (depth_once, wrapper_depth()),
)
result = ResultMessage(
    subtype='success',
    duration_ms=1,
    duration_api_ms=1,
    is_error=False,
    num_turns=1,
    session_id='s-tok',
    result='Chào anh',
    usage={
        'input_tokens': 9,
        'cache_read_input_tokens': 13357,
        'cache_creation_input_tokens': 47442,
        'output_tokens': 30,
    },
)
events, _session = ENG.map_message(result)
finals = [event for event in events if event.get('type') == 'final']
check(
    'engine Claude Code báo tokens_cache_read trên sự kiện final',
    finals and finals[0].get('tokens_cache_read') == 13357 and finals[0].get('tokens_in') == 60808,
    finals,
)
codex_source = (SERVER / 'codex_steer.py').read_text(encoding='utf-8')
check(
    'Codex exposes cache through the deduplicated usage accumulator',
    all(
        needle in codex_source
        for needle in (
            "self.usage.observe(params.get('tokenUsage') or {})",
            'self.usage.input, self.usage.cache, self.usage.output',
            "'tokens_cache_read': tokens_cache",
        )
    ),
)
app_source = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')
# The line under an answer NO LONGER shows a token count (it used to show new tokens minus the
# cached part). The engine still reports tokens_cache_read as above; the number lives only on the
# Usage page now.
context_line = app_source[
    app_source.index('function drawContextLine(') : app_source.index(
        'async function updateTelegramStatus'
    )
]
check(
    'dòng dưới câu trả lời không còn số token',
    not any(gone in context_line for gone in ('" token"', "' token'", 'ctx_in', 'formatTokens'))
    and 'msg-ctx' in context_line,
)
for lang in ('vi', 'en'):
    strings = json.loads((ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    check(
        f'i18n {lang}: bỏ hai chú thích token không còn dùng',
        'app.ctx_hint_tokens' not in strings and 'app.ctx_hint_tokens_new' not in strings,
    )

print()
if fails:
    raise SystemExit(f'FAIL {len(fails)}: ' + '; '.join(fails[:4]))
print('Tất cả xanh.')
