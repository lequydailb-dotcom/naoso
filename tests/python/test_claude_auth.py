"""How the Claude Code plan authenticates, and whether the warning speaks up at the right moment.

    python tests/run.py claude_auth

Background: the path where Naota read the Claude Code sign-in token itself and called
api.anthropic.com directly is gone (Anthropic forbids it, and someone had an account locked over
it). Running background work on the subscription plan is deliberately NOT hard-blocked, since that
is the owner's call. In exchange two things must always hold, and this file guards both:

  1. With `api_key` chosen, the key MUST reach the `claude` process, and picking api_key without
     pasting a key must not break chat turns.
  2. The warning shows exactly when it matters (the subscription carries background work) and
     stays quiet otherwise; a warning that flashes all the time teaches people to ignore it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import re
import sys

import claude_auth  # noqa: E402

broken = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        broken.append(name)


def model_settings(auth=None, key='', background=None):
    """A settings dict with just the model fields this module reads."""
    model = {}
    if auth is not None:
        model['claude_auth'] = auth
    if key:
        model['anthropic_api_key'] = key
    if background is not None:
        model['auxiliary'] = {'provider': background, 'model': ''}
    return {'model': model}


mode_of = claude_auth.che_do
env_of = claude_auth.env_cho_cli
warning_of = claude_auth.canh_bao_neu_can
SUBSCRIPTION, API_KEY = claude_auth.SUBSCRIPTION, claude_auth.API_KEY

# --- 1. reading the mode
check('mặc định là gói subscription', mode_of(model_settings()) == SUBSCRIPTION)
check('chọn api_key thì đọc ra api_key', mode_of(model_settings(auth='api_key')) == API_KEY)
check(
    'hoa/thường và khoảng trắng không làm lệch',
    mode_of(model_settings(auth='  API_KEY ')) == API_KEY,
)
for odd in ('', None, 'apikey', 'subscription', 'full', 1, True):
    check(
        f'giá trị lạ {odd!r} -> về subscription (fail-safe về cái không tốn tiền)',
        mode_of(model_settings(auth=odd)) == SUBSCRIPTION,
    )
check('cấu hình rỗng hoàn toàn cũng không nổ', mode_of({}) == SUBSCRIPTION)

# --- 2. environment handed to the `claude` process
check(
    'chế độ subscription -> KHÔNG truyền env (để CLI dùng phiên đăng nhập sẵn)',
    env_of(model_settings(key='sk-ant-x')) == {},
)
check(
    'chế độ api_key + có key -> truyền ANTHROPIC_API_KEY',
    env_of(model_settings(auth='api_key', key='sk-ant-x')) == {'ANTHROPIC_API_KEY': 'sk-ant-x'},
)
# A common real sequence: the owner picks "API key" first and goes looking for the key later. An
# empty env falls back to the existing sign-in; {"ANTHROPIC_API_KEY": ""} would fail every turn on
# authentication.
check(
    'chọn api_key mà QUÊN dán key -> lui về phiên sẵn có, không làm chết lượt chat',
    env_of(model_settings(auth='api_key')) == {},
)

# --- 3. the warning: on when it matters, silent when it does not
check(
    'subscription + việc nền chạy Claude -> CÓ cảnh báo',
    warning_of(model_settings(background='anthropic-cli')) != '',
)
check(
    'việc nền thiếu hẳn provider (cấu hình cũ = Claude) -> vẫn CÓ cảnh báo',
    warning_of(model_settings()) != '',
)
check(
    'subscription nhưng việc nền đã trỏ provider khác -> im',
    warning_of(model_settings(background='groq')) == '',
)
check(
    'đã chuyển sang api_key -> im, kể cả khi việc nền vẫn là Claude',
    warning_of(model_settings(auth='api_key', key='sk', background='anthropic-cli')) == '',
)

full_warning = warning_of(model_settings())
for phrase in ('cá nhân', 'VPS', 'khoá tài khoản', 'API key'):
    check(f'cảnh báo nói rõ {phrase!r}', phrase in full_warning)
EM_DASH = '\u2014'
check('cảnh báo không dùng em dash (luật trình bày của Naota)', EM_DASH not in full_warning)
check('câu ngắn cũng không dùng em dash', EM_DASH not in claude_auth.CANH_BAO_NGAN)

# --- 4. the SDK engine really reads this mode
sdk_src = (SERVER / 'claude_sdk_engine.py').read_text(encoding='utf-8')
check('engine SDK gọi claude_auth.env_cho_cli', 'claude_auth.env_cho_cli()' in sdk_src)
# Replacing the env outright instead of merging leaves the child without PATH/HOME, and it dies
# before saying hello.
check('env được MERGE với os.environ, không thay thế', '{**os.environ, **auth_env}' in sdk_src)
check('có nhánh system prompt trần cho đường tiết kiệm', 'self.system_prompt_raw' in sdk_src)

# --- 5. the server accepts and normalises the choice made on the Models page
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
check('POST /settings nhận khoá claude_auth', '"claude_auth" in patch' in main_src)
check(
    '/providers trả chế độ + cảnh báo cho thẻ Claude Code',
    '"auth_mode": claude_auth.che_do(cfg)' in main_src
    and '"auth_warning": claude_auth.canh_bao_neu_can(cfg)' in main_src,
)
console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
SAVE_ON_CHANGE = re.compile(
    r"querySelectorAll\('input\[name=\"claudeAuth\"\]'\)\.forEach\(\((\w+)\) =>[\s\S]{0,200}"
    r"saveSetting\(['\"]model['\"], \{ claude_auth: \1\.value \}\)"
)
check(
    'trang Models có ô chọn và có gửi lên server',
    'name="claudeAuth"' in console_js and SAVE_ON_CHANGE.search(console_js) is not None,
)

print()
if broken:
    print(f'{len(broken)} test HỎNG: ' + ', '.join(broken))
    sys.exit(1)
print('Tất cả test claude_auth đã qua.')
