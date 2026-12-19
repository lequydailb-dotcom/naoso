"""Passwords in URL userinfo (`https://user:PASSWORD@host`, `https://TOKEN@host`) are masked.

    python tests/run.py url_userinfo_redaction

A proxy, git remote or internal server link printed by a command or an error kept its password in
full: only database schemes were masked. Usernames, hosts, shop handles and placeholders stay readable.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

from secret_redact import redact_secrets  # noqa: E402

_fails = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


masked = [
    (
        'https://shopadmin:Pa55word2026@erp.example.vn/api',
        'Pa55word2026',
        'https://shopadmin:***@erp.example.vn/api',
    ),
    ('HTTPS_PROXY=http://bob:S3cr3tProxy@proxy.local:3128', 'S3cr3tProxy', None),
    ('origin  https://dev:abcDEF123456@git.example.com/a/b.git (fetch)', 'abcDEF123456', None),
    (
        "fatal: unable to access 'https://Zq8xT2mK9pLw4nR7@git.example.com/x.git/'",
        'Zq8xT2mK9pLw4nR7',
        None,
    ),
    ('wss://bot:wsPassw0rd99@chat.example.com/socket', 'wsPassw0rd99', None),
    ('ftp://upload:ftpS3cret77@files.example.com/in', 'ftpS3cret77', None),
    ('rediss://:cachePw2026x@cache.example.com:6380/0', 'cachePw2026x', None),
    ('amqps://app:mqPassword9@mq.example.com/vhost', 'mqPassword9', None),
]
for text, secret, want in masked:
    out = redact_secrets(text)
    check(f'masked: {text!r} -> {out!r}', secret not in out and (want is None or out == want))

kept = [
    'ssh://git@github.com/shop/app.git',
    'https://www.tiktok.com/@shopname/video/123',
    'https://shop.example.vn/@handle',
    'mailto:ann@shop.example.vn',
    'see ?q=user@example.com and https://x.example/a?mail=a@b.c',
    'https://user:{pw}@host.example',
    'https://user:${PROXY_PASSWORD}@host.example',
    'https://user:<password>@host.example',
    'https://user:password@example.com',
    'https://user:***@host.example',
    '{"url": "https://schema.org", "@type": "Product"}',
    '// TODO: ask me@example.com',
    'https://bob@example.com/x',
]
for text in kept:
    out = redact_secrets(text)
    check(f'kept: {text!r} -> {out!r}', out == text)

once = redact_secrets('http://bob:S3cr3tProxy@proxy.local:3128')
check(f'masked once: {once}', redact_secrets(once) == once)

if _fails:
    print(f'\n{len(_fails)} FAIL')
    sys.exit(1)
print('\nall ok')
