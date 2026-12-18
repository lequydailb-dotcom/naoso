"""Any-case `key=value`, quoted passwords and credential query parameters are masked before text leaves the server.

    python tests/run.py secret_assign_redaction

An error text from the Graph API carries the Page token in its link (`?access_token=EAAG...`), a log line
reads `db password=hunter2x`, a quoted password holds an apostrophe. None of them is env-shaped, so the
upper-case rule let them through. Code and prose must stay readable.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

from secret_redact import redact_secrets  # noqa: E402

_fails = []
PAGE_TOKEN = 'EAAGm0PX4ZCpsBAKZCx9yQ7rT2'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def hidden(text, secret):
    out = redact_secrets(text)
    return secret not in out, out


# ---- values that must not survive ----
cases = [
    (
        'graph api link',
        f"Client error '400' for url 'https://graph.facebook.com/v19.0/me/messages?access_token={PAGE_TOKEN}&x=1'",
        PAGE_TOKEN,
    ),
    ('bare password mid-line', 'login failed user=shop01 password=hunter2xyz retry', 'hunter2xyz'),
    ('apostrophe inside double quotes', 'password="can\'t guess this one"', 'guess'),
    ('double quote inside single quotes', 'db_password: \'say "hi" 42x\' end', 'say'),
    ('escaped quote inside value', 'password="ab\\"cd99" next', 'cd99'),
    ('client_secret any case', 'client_secret=Ab12Cd34Ef56Gh78 ok', 'Ab12Cd34Ef56Gh78'),
    ('colon form', 'pwd: hunter2', 'hunter2'),
    ('shop partner key', 'partner_key=9f8e7d6c5b4a39281706', '9f8e7d6c5b4a39281706'),
    (
        'oauth code in callback',
        'https://shop.example/cb?code=4/0AbCdEfGhIjKl&state=1',
        '4/0AbCdEfGhIjKl',
    ),
    (
        'signed storage link',
        'https://files.example/a.pdf?X-Amz-Signature=9f8e7d6c5b4a3928',
        '9f8e7d6c5b4a3928',
    ),
    ('argv flag', 'mysql --password=s3cr3t! -h db', 's3cr3t!'),
    ('passphrase', 'passphrase=open-sesame-77', 'open-sesame-77'),
]
for name, text, secret in cases:
    ok, out = hidden(text, secret)
    check(f'{name}: {out}', ok)

# ---- a password loses its whole value, an API key keeps its vendor shape ----
out = redact_secrets('password="correct horse battery staple"')
check(f'long password masked whole: {out}', out == 'password="***"')
out = redact_secrets(f'access_token={PAGE_TOKEN}')
check(
    f'token keeps head and tail: {out}',
    out.startswith('access_token=EAAGm0...') and PAGE_TOKEN not in out,
)

# ---- text that must stay as it is ----
keep = [
    'password=self.password',
    'token = os.getenv("SHOP_TOKEN")',
    'max_tokens=4096 token_count=12 tokens=300',
    'password_reset=abc123x passwordless=true',
    'PWD=/home/shop/app',
    'pwd=~/naota',
    'password=None token=null',
    'Token: 5000',
    'secret: tôi thích màu xanh',
    'time 12:30 token: ok',
    'https://example.com/path?page=2&sort=new',
    '?code=short',
    'api_key = "abc"',
    'if password == other:',
    'password=***',
]
for text in keep:
    out = redact_secrets(text)
    check(f'kept: {text!r} -> {out!r}', out == text)

# ---- an already-masked value is not masked twice ----
once = redact_secrets('DB_PASSWORD=Zx9kq2LmN0pQr7sT1uVwAB')
check(f'masked once: {once}', redact_secrets(once) == once)

if _fails:
    print(f'\n{len(_fails)} FAIL')
    sys.exit(1)
print('\nall ok')
