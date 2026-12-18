"""Credentials found by their field name are masked before text leaves the server.

    python tests/run.py secret_field_redaction

A shop's POS or shipping key has no known prefix (sk-, AIza...), so it is caught by the name of the
field that holds it: KEY=value lines (`cat .env`), JSON and Python-repr fields (a number included:
YAML loads an all-digit key as an int and json.dumps prints it bare), YAML lines. Code must stay
readable: env lookups, type hints, comparisons and counters keep their text.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import sys

from secret_redact import redact_secrets, secret_key_strength  # noqa: E402

_fails = []
SECRET = 918273645546372819
HEX = '9f8e7d6c5b4a39281706f5e4d3c2b1a0'
MIXED = 'a8F3kd9sKd0alsQ2xx'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


# ---- key policy ----
for key in (
    'api_key',
    'PANCAKE_API_KEY',
    'apiKey',
    'DB_PASSWORD',
    'client_secret',
    'shop_token',
    'access-token',
    'DB_PASS',
    'smtp_pw',
    'privateKey',
    'credentials',
):
    check(f'secret key: {key}', bool(secret_key_strength(key)))
for key in (
    'max_tokens',
    'token_count',
    'password_policy',
    'sort_key',
    'key',
    'port',
    'pass',
    'monkey',
    'keyboard',
):
    check(f'not a secret key: {key}', not secret_key_strength(key))

# ---- KEY=value ----
out = redact_secrets(f"PANCAKE_API_KEY={HEX}\nexport GHN_TOKEN='{MIXED}'\nDB_PASSWORD=hunter2\n")
check('env: opaque api key masked', HEX not in out and 'PANCAKE_API_KEY=' in out)
check('env: quoted token masked, quote kept', MIXED not in out and "GHN_TOKEN='" in out)
check('env: password masked at any length', 'hunter2' not in out)
for code in (
    'TOKEN=local',
    'MAX_TOKENS=4096',
    "API_KEY = os.getenv('X')",
    'SECRET = os.urandom(16)',
    'if KEY == x:',
    'PASSWORD=$DB_PW',
    'PATH=/usr/bin',
    'DEBUG=true',
    'PASSWORD=***',
):
    check(f'env: kept as is: {code}', redact_secrets(code) == code)

# ---- JSON / repr, numbers included ----
fields = {
    'api_key': SECRET,
    'DB_PASSWORD': 123456,
    'max_tokens': 4096,
    'token_count': 7,
    'token': True,
    'port': 8080,
    'shop_token': MIXED,
}
for label, text in (
    ('json', json.dumps(fields)),
    ('escaped json', json.dumps({'output': json.dumps(fields)})),
    ('repr', str(fields)),
):
    out = redact_secrets(text)
    check(f'{label}: numeric api key masked', str(SECRET) not in out)
    check(f'{label}: numeric password masked', '123456' not in out)
    check(f'{label}: string token masked', MIXED not in out)
    check(f'{label}: counters and ports kept', '4096' in out and ': 7' in out and '8080' in out)
out = redact_secrets(json.dumps(fields))
check(
    'json stays valid with numbers turned into masked strings',
    json.loads(out)['api_key'] == '***'
    and json.loads(out)['max_tokens'] == 4096
    and json.loads(out)['token'] is True,
)
check(
    'escaped json stays valid',
    isinstance(
        json.loads(
            json.loads(redact_secrets(json.dumps({'output': json.dumps(fields)})))['output']
        ),
        dict,
    ),
)
check('repr: short password masked', 'hunter2' not in redact_secrets(str({'password': 'hunter2'})))
check('repr: sort key kept', redact_secrets(str({'sort_key': 'name'})) == str({'sort_key': 'name'}))

# ---- YAML lines ----
yaml = f'api_key: {SECRET}\npassword: str\nclient_secret: "abc"\napiKey: \'{MIXED}\',\nkey: value\n'
out = redact_secrets(yaml)
check('yaml: numeric key masked whole', str(SECRET) not in out and 'api_key: ***' in out)
check('yaml: quoted secret masked', 'client_secret: "***"' in out)
check('yaml: object literal key masked', MIXED not in out)
check('yaml: type hint kept', 'password: str\n' in out)
check('yaml: plain key line kept', 'key: value' in out)
for code in (
    "    password: str = ''",
    'def f(password: str, token: Optional[str]):',
    'The token is used to sign in. Use a strong password.',
    '{{api_key}}',
):
    check(f'code/prose kept: {code}', redact_secrets(code) == code)

# ---- the older prefix rules still run and are not double-masked ----
out = redact_secrets('OPENAI_API_KEY=sk-proj-abcdefghijklmnop1234')
check('prefix rule keeps its head...tail label', out == 'OPENAI_API_KEY=sk-pro...1234')

# ---- no pathological slowdown on big output ----
import time  # noqa: E402

big = ('{"api_key": "x", "token": 5} KEY=abc password: zz\n' * 20000) + '\\' * 50000 + 'A' * 100000
t0 = time.time()
redact_secrets(big)
check('2 MB of output masked in under 3 s', time.time() - t0 < 3)

if _fails:
    print(f'\n{len(_fails)} FAIL')
    sys.exit(1)
print('\nall ok')
