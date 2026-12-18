"""Che bí mật (API key, token bot, JWT, mật khẩu trong chuỗi kết nối) trước khi chữ rời máy chủ.

Tách khỏi main.py để terminal của engine API (`coding_terminal`) dùng chung đúng một
bộ mẫu với nhật ký hội thoại: hai bản sao của cùng một danh sách regex là hai danh sách sẽ lệch
nhau ở lần thêm nhà cung cấp mới đầu tiên. Không import main (main import module này).
"""

from __future__ import annotations

import re

# Redaction patterns - port subset từ hermes-agent/agent/redact.py.
# Bảo vệ log_conversation() khỏi việc ghi vĩnh viễn API key / Telegram bot token /
# JWT vào brain/memory/conversations/*.md khi user vô tình paste vào chat
# (file này thường bị commit lên git → leak vĩnh viễn).
_SECRET_PREFIX_RE = re.compile(
    r'(?<![A-Za-z0-9_-])('
    r'sk-[A-Za-z0-9_-]{10,}'  # OpenAI / Anthropic (sk-ant) / OpenRouter (sk-or)
    r'|xai-[A-Za-z0-9]{20,}'  # xAI Grok
    r'|gsk_[A-Za-z0-9]{10,}'  # Groq
    r'|ghp_[A-Za-z0-9]{10,}'  # GitHub PAT classic
    r'|gho_[A-Za-z0-9]{10,}'  # GitHub OAuth
    r'|github_pat_[A-Za-z0-9_]{10,}'  # GitHub PAT fine-grained
    r'|AIza[A-Za-z0-9_-]{30,}'  # Google API key
    r'|hf_[A-Za-z0-9]{10,}'  # HuggingFace
    r'|tvly-[A-Za-z0-9]{10,}'  # Tavily
    r')(?![A-Za-z0-9_-])'
)
_JWT_RE = re.compile(r'eyJ[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_=-]{4,}){0,2}')
_TELEGRAM_BOT_RE = re.compile(r'(bot)?(\d{8,}):([-A-Za-z0-9_]{30,})')
_AUTH_HEADER_RE = re.compile(r'(authorization\s*:\s*)([A-Za-z][\w.+-]*\s+)?(\S+)', re.IGNORECASE)
_DB_CONN_RE = re.compile(
    r'((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|rediss?|amqps?)://[^:\s]+:)([^@\s]+)(@)',
    re.IGNORECASE,
)

# Passwords in URL userinfo for every other scheme.
# Adapted from Hermes Agent (MIT, Nous Research): agent/redact.py (_URL_USERINFO_PAIR_RE,
# _redact_userinfo_passwords, _URL_BARE_TOKEN_RE) and agent/redact_db_url.py (_is_userinfo_placeholder).
# A proxy (`http://user:pass@proxy:3128`), a git remote (`https://user:pass@git.example/x.git`) or an
# internal server URL printed by a command or an error kept its password in full: only DB schemes were
# masked. The username and host stay readable for diagnosis.
_URL_USERINFO_PAIR_RE = re.compile(r"(//)([^/\s?#@\"']+)@")
# `https://TOKEN@host` (no colon): a single opaque credential in the userinfo slot, e.g.
# `git remote set-url origin https://<token>@github.com/...`. 8+ chars so short usernames
# (`ssh://git@host`) stay; `/` is excluded so an `@` in a path or query never counts.
_URL_BARE_TOKEN_RE = re.compile(
    r"((?:https?|wss?|git|ssh|ftps?|sftp)://)([^\s:@/\"']{8,})(@[^\s]+)",
    re.IGNORECASE,
)
_USERINFO_PLACEHOLDER_RE = re.compile(
    r'\{.*\}|<[^<>]+>|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|%[A-Z_][A-Z0-9_]*%|\*+|x+',
)
_USERINFO_PLACEHOLDER_WORDS = frozenset(
    {'password', 'passwd', 'pass', 'pw', 'pwd', 'secret', 'token'}
)


def _is_userinfo_placeholder(value: str) -> bool:
    """A template (`{pw}`, `${TOKEN}`), docs placeholder, field name or existing mask, not a secret."""
    return (
        _USERINFO_PLACEHOLDER_RE.fullmatch(value) is not None
        or value.casefold() in _USERINFO_PLACEHOLDER_WORDS
    )


def _redact_url_userinfo(text: str) -> str:
    """Mask `scheme://user:PASSWORD@host` and `scheme://TOKEN@host`, keeping scheme, user and host."""

    def _pair(m):
        user, sep, password = m.group(2).partition(':')
        if not sep or not password or _is_userinfo_placeholder(password):
            return m.group(0)
        return f'{m.group(1)}{user}:***@'

    def _bare(m):
        token = m.group(2)
        if _is_userinfo_placeholder(token):
            return m.group(0)
        return f'{m.group(1)}{_mask_secret(token)}{m.group(3)}'

    text = _URL_BARE_TOKEN_RE.sub(_bare, text)
    return _URL_USERINFO_PAIR_RE.sub(_pair, text)


def _mask_secret(token: str) -> str:
    """head6...tail4 nếu đủ dài, ngược lại '***' để không leak token ngắn."""
    if not token or len(token) < 18:
        return '***'
    return f'{token[:6]}...{token[-4:]}'


def redact_secrets(text: str) -> str:
    """Mask API key / Telegram token / JWT / DB password trước khi ghi log.

    Cheap substring pre-check trước mỗi regex để không phí cycle trên dòng
    text bình thường (pattern Hermes - ~3x faster trên log thông thường).
    """
    if not text or not isinstance(text, str):
        return text
    if 'eyJ' in text:
        text = _JWT_RE.sub(lambda m: _mask_secret(m.group(0)), text)
    if any(
        s in text
        for s in ('sk-', 'xai-', 'gsk_', 'ghp_', 'gho_', 'github_pat_', 'AIza', 'hf_', 'tvly-')
    ):
        text = _SECRET_PREFIX_RE.sub(lambda m: _mask_secret(m.group(1)), text)
    if ':' in text:

        def _redact_tg(m):
            prefix = m.group(1) or ''
            digits = m.group(2)
            return f'{prefix}{digits}:***'

        text = _TELEGRAM_BOT_RE.sub(_redact_tg, text)
    if 'uthorization' in text:
        text = _AUTH_HEADER_RE.sub(
            lambda m: m.group(1) + (m.group(2) or '') + _mask_secret(m.group(3)),
            text,
        )
    if '://' in text:
        text = _DB_CONN_RE.sub(lambda m: f'{m.group(1)}***{m.group(3)}', text)
    if '@' in text and '//' in text:
        text = _redact_url_userinfo(text)
    return redact_secret_fields(text)


# ---------------------------------------------------------------------------
# Credentials found by the NAME of the field that holds them.
# Adapted from Hermes Agent (MIT, Nous Research): agent/redact.py (_ENV_ASSIGN_RE, _JSON_FIELD_RE,
# _PYTHON_REPR_FIELD_RE, _NUMERIC_FIELD_RE, _looks_like_opaque_credential, _should_redact_assignment).
#
# The prefix rules above only catch keys whose shape is known (sk-, AIza...). A shop's POS, shipping or
# marketplace key has no such prefix, so `PANCAKE_API_KEY=9f8e...` printed by `cat .env`, a config dump
# `{"api_key": "..."}` or an all-digit key (`"api_key": 918273645546372819`, which YAML loads as an int and
# json.dumps prints unquoted) went through in full. These rules mask the value by the key's name instead.
# ---------------------------------------------------------------------------

# Last word of a key that always names a credential, whatever the value looks like.
_STRONG_LAST_WORDS = frozenset(
    {'password', 'passwd', 'pwd', 'passphrase', 'secret', 'credential', 'credentials'}
)
# Last word that names a credential only when the value also looks like one (`TOKEN=local` is not).
_WEAK_LAST_WORDS = frozenset({'token', 'apikey'})
# `<qualifier>_key` names a credential; a bare `key` (cache key, sort key) does not.
_KEY_QUALIFIERS = frozenset(
    {
        'api',
        'secret',
        'private',
        'access',
        'signing',
        'client',
        'master',
        'encryption',
        'hmac',
        'app',
        'auth',
        'license',
        'partner',
    }
)
# `DB_PASS`, `SMTP_PW`: short forms count only after a qualifier word.
_SHORT_PASSWORD_WORDS = frozenset({'pass', 'pw'})
_CONFIG_LITERALS = frozenset(
    {'true', 'false', 'yes', 'no', 'on', 'off', 'null', 'none', 'nil', 'undefined'}
)
_CAMEL_RE = re.compile(r'(?<=[a-z0-9])(?=[A-Z])')
_LOOKUP_VALUE_RE = re.compile(r'^(?:os\.(?:getenv|environ)|process\.env|\$|<|\{\{|%\()')
_ALREADY_MASKED_RE = re.compile(r'\*\*\*|^\S{1,6}\.\.\.\S{4}$')


def _key_words(key: str) -> list:
    return [w for w in re.split(r'[_.\-]+', _CAMEL_RE.sub('_', key).lower()) if w]


def secret_key_strength(key: str) -> str:
    """'strong' when the key names a credential outright, 'weak' when it does only for an opaque value,
    '' otherwise. Judged on the LAST word so `token_count`, `max_tokens`, `password_policy` stay readable."""
    words = _key_words(key or '')
    if not words:
        return ''
    last = words[-1]
    prev = words[-2] if len(words) > 1 else ''
    if last in _STRONG_LAST_WORDS or (last in _SHORT_PASSWORD_WORDS and prev):
        return 'strong'
    if last in _WEAK_LAST_WORDS:
        return 'weak'
    if last == 'key' and prev in _KEY_QUALIFIERS:
        return (
            'strong'
            if prev in ('secret', 'private', 'signing', 'master', 'encryption', 'hmac')
            else 'weak'
        )
    return ''


def looks_like_opaque_credential(value: str) -> bool:
    """Credential-like shape, so short technical values (`local`, `CPU`) are not masked for their key name."""
    if len(value) >= 16 and re.fullmatch(r'[A-Fa-f0-9]+', value):
        return True
    if len(value) >= 20 and re.fullmatch(r'[A-Za-z0-9_./+=:-]+', value):
        return True
    if len(value) < 12 or ' ' in value:
        return False
    return sum(bool(re.search(p, value)) for p in (r'[a-z]', r'[A-Z]', r'[0-9]')) >= 2


def _should_mask(key: str, value: str, *, quoted: bool = True) -> bool:
    strength = secret_key_strength(key)
    v = (value or '').strip()
    if not strength or not v or v.lower() in _CONFIG_LITERALS:
        return False
    if _LOOKUP_VALUE_RE.match(v) or _ALREADY_MASKED_RE.search(v):
        return False
    if strength == 'strong' and quoted:
        return True
    return looks_like_opaque_credential(v) or (v.isdigit() and len(v) >= 6)


# KEY=value with an upper-case key (an all-caps name is almost never prose). `==` is a comparison.
_ENV_ASSIGN_RE = re.compile(
    r'(?<![A-Za-z0-9_$])([A-Z][A-Z0-9_]{0,80})([ \t]*=(?!=)[ \t]*)'
    r"(?:\"([^\"\n]*)\"|'([^'\n]*)'|([^\s'\"]+))"
)
# "key": "value" / 'key': 'value', also inside a JSON-encoded string (\"key\": \"value\").
_FIELD_RES = tuple(
    re.compile(
        r'(?<!\\)(\\*)'
        + q
        + r'([A-Za-z0-9_.\-]{1,128})\1'
        + q
        + r'(\s*:\s*)\1'
        + q
        + r'([^'
        + q
        + r'\\\n]{1,4096})\1'
        + q
    )
    for q in ('"', "'")
)
# A bare number under a quoted key: "api_key": 918273645546372819.
_NUMERIC_FIELD_RE = re.compile(
    r"(?<!\\)(\\*)([\"'])([A-Za-z0-9_.\-]{1,128})\1\2(\s*:\s*)(-?\d[\d.eE+\-]*)(?![\w.])"
)
# YAML / object-literal line: `  api_key: 918273645546372819` or `apiKey: "abc...",`.
_YAML_LINE_RE = re.compile(
    r"^([ \t]*(?:-[ \t]+)?)([A-Za-z_][A-Za-z0-9_.\-]{0,80})(:[ \t]+)(?:\"([^\"\n]*)\"|'([^'\n]*)'|([^\s'\"#,]+))"
    r'(?=[ \t]*,?[ \t]*(?:#.*)?\r?$)',
    re.MULTILINE,
)
_FIELD_HINTS = ('key', 'token', 'secret', 'pass', 'pw', 'credential')

# Any-case `key=value` / `key: value` anywhere in a line. The upper-case rule above reads env-shaped names
# only, so a Graph API link inside an error text (`...?access_token=EAAG...`), a log line `db password=hunter2x`
# or `password="can't guess"` (an apostrophe inside a double-quoted value) went through in full. A quoted
# value runs to its OWN closing quote, backslash escapes included.
# Adapted from Hermes Agent (MIT, Nous Research): hermes_cli/debug_redaction.py (_SECRET_ASSIGN_RE,
# _NOT_A_SECRET_VALUE_RE) and agent/redact.py (_SENSITIVE_QUERY_PARAMS).
_ASSIGN_RE = re.compile(
    r"(?<![A-Za-z0-9_$.])(?P<kq>[\"']?)(?P<key>[A-Za-z][A-Za-z0-9_.\-]{0,80})(?P=kq)"
    r'(?P<sep>[ \t]*(?:=(?!=)|:(?![/:]))[ \t]*)'
    r"(?:(?P<vq>[\"'])(?P<qvalue>(?:\\.|(?!(?P=vq))[^\\\r\n]){1,4096})(?P=vq)"
    r"|(?P<value>[^\s,;&}\]\"'<>()\[]{1,4096}))"
)
# A bare identifier or attribute (`password=self.password`, `token: user_token`) is code, not a value.
_PASSWORD_WORDS = frozenset({'password', 'passwd', 'pwd', 'passphrase', 'pass', 'pw', 'secret'})
_CODE_REFERENCE_RE = re.compile(r'[A-Za-z_][A-Za-z_]*(?:\.[A-Za-z_][A-Za-z_]*)*')
# Query parameters that carry a credential although their name alone does not say so to the rules above
# (`?key=`, `&sig=`, an OAuth `code=`, pre-signed storage links).
_QUERY_SECRET_RE = re.compile(
    r"(?<=[?&])(key|sig|signature|code|auth|jwt|session|usertoken|x-amz-signature|x-goog-signature)=([^&#\s\"'<>]{8,})",
    re.IGNORECASE,
)


def _sub_assign(m: re.Match) -> str:
    key, quoted = m.group('key'), m.group('vq') is not None
    value = m.group('qvalue') if quoted else m.group('value')
    v = (value or '').strip()
    strength = secret_key_strength(key)
    if not strength or not v or _ALREADY_MASKED_RE.search(v):
        return m.group(0)
    if _key_words(key)[-1] == 'pwd' and v[:1] in '/~':
        return m.group(0)  # PWD=/home/me in an environment dump is the working directory
    mask = _should_mask(key, v, quoted=quoted)
    if not mask and strength == 'strong' and not quoted:
        # A plain word after `password=` in a log line is the password; a code reference is not. After a
        # colon the word must hold a digit or a symbol, so prose ("secret: tôi thích") stays readable.
        mask = (
            v.lower() not in _CONFIG_LITERALS
            and not _LOOKUP_VALUE_RE.match(v)
            and not _CODE_REFERENCE_RE.fullmatch(v)
            and ('=' in m.group('sep') or not v.isalpha())
        )
    if not mask:
        return m.group(0)
    # A password's head and tail are part of the password: drop it whole. API keys keep their vendor shape.
    masked = '***' if _key_words(key)[-1] in _PASSWORD_WORDS else _mask_value(v)
    q = m.group('vq') or ''
    kq = m.group('kq')
    return f"{kq}{key}{kq}{m.group('sep')}{q}{masked}{q}"


def _mask_value(value: str) -> str:
    """head...tail keeps the vendor shape for long keys; an all-digit key keeps nothing (6+4 of 18 digits is
    most of it)."""
    return '***' if value.isdigit() else _mask_secret(value)


def _sub_env(m: re.Match) -> str:
    key = m.group(1)
    value = next(g for g in (m.group(3), m.group(4), m.group(5)) if g is not None)
    # An unquoted call (`SECRET = os.urandom(16)`) is code, not a leaked value.
    if m.group(5) is not None and '(' in value:
        return m.group(0)
    if _key_words(key)[-1] == 'pwd' and value[:1] in '/~':
        return m.group(0)  # PWD=/home/me in an environment dump is the working directory
    if not _should_mask(key, value):
        return m.group(0)
    masked = _mask_value(value)
    if m.group(3) is not None:
        masked = f'"{masked}"'
    elif m.group(4) is not None:
        masked = f"'{masked}'"
    return f'{key}{m.group(2)}{masked}'


def _sub_field(m: re.Match) -> str:
    esc, key, sep, value = m.group(1), m.group(2), m.group(3), m.group(4)
    if not _should_mask(key, value):
        return m.group(0)
    q = m.group(0)[len(esc)]
    return f'{esc}{q}{key}{esc}{q}{sep}{esc}{q}{_mask_value(value)}{esc}{q}'


def _sub_numeric(m: re.Match) -> str:
    esc, q, key, sep = m.group(1), m.group(2), m.group(3), m.group(4)
    if not secret_key_strength(key):
        return m.group(0)
    return f'{esc}{q}{key}{esc}{q}{sep}{esc}{q}***{esc}{q}'


def _sub_yaml(m: re.Match) -> str:
    quoted = m.group(4) is not None or m.group(5) is not None
    value = next(g for g in (m.group(4), m.group(5), m.group(6)) if g is not None)
    if not _should_mask(m.group(2), value, quoted=quoted):
        return m.group(0)
    masked = _mask_value(value)
    if m.group(4) is not None:
        masked = f'"{masked}"'
    elif m.group(5) is not None:
        masked = f"'{masked}'"
    return f'{m.group(1)}{m.group(2)}{m.group(3)}{masked}'


def redact_secret_fields(text: str) -> str:
    """Mask credential values found by their field name: KEY=value, JSON/repr fields (numbers included),
    YAML lines. Called by redact_secrets; safe on any text (code keeps env lookups and type hints)."""
    if not text or not isinstance(text, str):
        return text
    if '=' in text and ('?' in text or '&' in text):
        text = _QUERY_SECRET_RE.sub(lambda m: f'{m.group(1)}={_mask_value(m.group(2))}', text)
    low = text.lower()
    if not any(h in low for h in _FIELD_HINTS):
        return text
    if '=' in text:
        text = _ENV_ASSIGN_RE.sub(_sub_env, text)
    if ':' in text:
        text = _NUMERIC_FIELD_RE.sub(_sub_numeric, text)
        for rx in _FIELD_RES:
            text = rx.sub(_sub_field, text)
        text = _YAML_LINE_RE.sub(_sub_yaml, text)
    if '=' in text or ':' in text:
        text = _ASSIGN_RE.sub(_sub_assign, text)
    return text
