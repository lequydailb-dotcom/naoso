"""How Naota's Claude Code engine signs in, and the warning that goes with each choice.

Background
----------
An early version took the OAuth access token Claude Code keeps in `~/.claude/.credentials.json`
and called `api.anthropic.com/v1/messages` with it directly. Anthropic does not allow that: a
Free/Pro/Max token is meant for Claude Code and Claude.ai only, and third party harnesses have been
blocked since 2026-04-04. The block works on the request fingerprint (the official CLI sends
telemetry and heartbeats a hand built request lacks). That code path is gone.

Naota never reads anyone's token now. It starts the real `claude` binary through
claude-agent-sdk and lets Anthropic's own product handle the sign-in. The owner picks a mode on
the Models page; every mode keeps the full toolset (Bash, WebFetch, MCP, resuming a session):

- `subscription`: the login Claude Code already has, i.e. the Pro/Max plan being paid for. No
  extra cost. It fits what Anthropic calls "ordinary, individual usage": one person on their own
  machine, typing. Background work around the clock on a VPS, or one account shared by several
  people, is outside that; see CANH_BAO_SUBSCRIPTION.
- `api_key`: `anthropic_api_key` is handed to `claude` through the environment and billed per use
  in the Claude Console. Anthropic names this route for third party products.
- `token`: the same plan, but signed in with the one-year token `claude setup-token` prints,
  passed to `claude` as CLAUDE_CODE_OAUTH_TOKEN. It exists because of an owner report: the plan
  login "reached its time limit and cannot be renewed" and every bot and job halted. Anthropic
  offers setup-token for unattended use (the CLI suggests it in that same error). Naota still does
  not touch the CLI's login; the owner hands this token over deliberately.

The subscription route is left open on purpose. The owner may weigh the risk; this module makes
sure the warning is in front of them when they do.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import time
from pathlib import Path

import config as cfgmod

SUBSCRIPTION = 'subscription'
API_KEY = 'api_key'
TOKEN = 'token'
MODES = (SUBSCRIPTION, TOKEN, API_KEY)

# `claude setup-token` makes a token valid for a year (the CLI states it). The expiry is not readable
# from the token, so Naota counts from the moment it was saved.
TOKEN_DAYS = 365
TOKEN_ENV = 'CLAUDE_CODE_OAUTH_TOKEN'
_SETUP_TOKEN_START = 'sk-ant-oat01-'
_SETUP_TOKEN_MIN_BODY = 20
_DAY_S = 86400
_API_KEY_ENV = 'ANTHROPIC_API_KEY'

# Shown word for word on the Models page and returned when background work is scheduled on the
# plan. Keep all three parts: what the plan covers, what makes usage look automated, the way out.
# The tone is calm and accurate: a real risk, no case recorded by Naota yet, report one if it happens.
CANH_BAO_SUBSCRIPTION = (
    'Gói Claude Pro/Ultra được Anthropic tính cho việc dùng cá nhân thông thường của Claude Code. Chạy nền '
    'liên tục (loop, nhắc hẹn, việc Kanban, chatbot), chạy trên VPS, hoặc nhiều người dùng chung một tài '
    'khoản nằm ngoài phạm vi đó nên có nguy cơ bị khoá tài khoản, dù tới nay Naota chưa ghi nhận trường hợp '
    'nào. Nếu bạn gặp, hãy báo cho nhà phát triển qua mục Issues trên GitHub của Naota. Muốn chạy nền yên tâm '
    "hơn thì đổi sang API key ở trang Models, hoặc trỏ 'model việc nền' sang một provider khác."
)

CANH_BAO_SUBSCRIPTION_EN = (
    'Anthropic counts a Claude Pro/Ultra plan for ordinary personal use of Claude Code. Continuous background '
    'runs (loops, reminders, Kanban work, chatbots), running on a VPS, or several people sharing one account '
    'fall outside that, so there is a risk of the account being locked, although Naota has no reported case '
    "so far. If it happens to you, please tell the developer through Issues on Naota's GitHub. For more peace "
    "of mind, switch to an API key on the Models page, or point the 'background model' at another provider."
)

# One sentence for tight spots: a badge, a tooltip, a status line.
CANH_BAO_NGAN = (
    'Chạy nền bằng gói subscription có nguy cơ bị khoá tài khoản, dù Naota chưa ghi nhận trường hợp nào. '
    'Dùng API key cho việc nền là yên tâm nhất.'
)
CANH_BAO_NGAN_EN = (
    'Running background work on a subscription plan carries a risk of the account being locked, though '
    'Naota has no reported case so far. An API key is the safest choice.'
)


def _resolve(settings) -> dict:
    """The settings passed in, or the saved ones when the caller gave none."""
    return cfgmod.read_settings() if settings is None else settings


def _model_field(settings: dict, key: str) -> str:
    return str((settings.get('model') or {}).get(key) or '').strip()


def che_do(settings: dict | None = None) -> str:
    """The sign-in mode: `subscription` (default), `token` or `api_key`; unknown values give the default."""
    chosen = _model_field(_resolve(settings), 'claude_auth').lower()
    return chosen if chosen in MODES else SUBSCRIPTION


def api_key(settings: dict | None = None) -> str:
    return _model_field(_resolve(settings), 'anthropic_api_key')


def oauth_token(settings: dict | None = None) -> str:
    """The long-lived token saved from the Models page, or ''."""
    return _model_field(_resolve(settings), 'claude_oauth_token')


def clean_token(raw: object) -> str:
    """Drop the spaces and line breaks a terminal copy adds to a pasted token."""
    return ''.join(str(raw or '').split())


def valid_token(tok: object) -> bool:
    """True when `tok` has the shape of a `claude setup-token` token (not an API key or a login code)."""
    candidate = clean_token(tok)
    body = candidate[len(_SETUP_TOKEN_START) :]
    return (
        candidate.startswith(_SETUP_TOKEN_START)
        and len(body) >= _SETUP_TOKEN_MIN_BODY
        and candidate.replace('-', '').replace('_', '').isalnum()
    )


def _saved_at(settings: dict) -> float:
    saved = 0.0
    with contextlib.suppress(TypeError, ValueError):
        saved = float((settings.get('model') or {}).get('claude_oauth_token_at') or 0)
    return saved


def token_info(settings: dict | None = None, now: float | None = None) -> dict:
    """What the Models card may show about the saved token (never the token): whether one is set,
    its last 4 characters, when it was saved, when it expires and how many days remain."""
    conf = _resolve(settings)
    token = oauth_token(conf)
    if not token:
        return {'set': False}
    saved = _saved_at(conf)
    moment = time.time() if now is None else now
    info = {'set': True, 'tail': token[-4:], 'saved_at': int(saved) if saved else 0}
    if not saved:
        return info
    ends = saved + TOKEN_DAYS * _DAY_S
    info.update(
        expires_at=int(ends), days_left=token_days_left(ends, moment), expired=ends <= moment
    )
    return info


def token_days_left(expires_at: float, now: float) -> int:
    """Whole days remaining, rounded up: a fresh token shows 365, and the final hours count as a day."""
    remaining = float(expires_at) - float(now)
    return max(0, math.ceil(remaining / _DAY_S))


# ---- Connectors from claude.ai when a long-lived token is saved ----
# Owner report: once Naota switched to the token, Claude Code stopped seeing the connectors added on
# claude.ai (Google Calendar, Gmail, Drive...). That is Claude Code's rule. A CLAUDE_CODE_OAUTH_TOKEN
# carries only the `user:inference` scope, and connectors load only for a login holding
# `user:mcp_servers` (a full `claude auth login`); setup-token cannot be given that scope.
# Therefore, in token mode, the machine's own login runs first IF it has that scope, with the token
# behind it. A turn that finds the login gone calls note_login_failed(); later turns use the token
# until the login file changes (a fresh sign-in), which clears the mark on its own. Only `scopes`,
# `expiresAt` and the presence of a refresh token are looked at, never a token value, the same
# limit connect_health and claude_token_gate keep. On macOS the login sits in the Keychain (no
# file), so the token is used as before.
CONNECTOR_SCOPE = 'user:mcp_servers'
_LOGIN_DEAD = dict(sig=None, at=0.0, claimed=False)
_CLAIM_WINDOW_S = 60.0
_LOGIN_READ_ERRORS = (OSError, ValueError, TypeError, AttributeError)


def login_file() -> Path:
    """Where the CLI keeps account 1's login (inside CLAUDE_CONFIG_DIR when the server sets it)."""
    config_dir = os.environ.get('CLAUDE_CONFIG_DIR') or ''
    if config_dir:
        return Path(config_dir) / '.credentials.json'
    home = os.environ.get('HOME') or os.path.expanduser('~')
    return Path(home, '.claude', '.credentials.json')


def _oauth_section(path: Path) -> dict:
    parsed = json.loads(path.read_text(encoding='utf-8')) or {}
    return parsed.get('claudeAiOauth') or {}


def _login_sig() -> tuple | None:
    """A fingerprint of the login file, (mtime_ns, size, expiresAt), or None without a file.

    It changes every time the CLI writes a new login."""
    path = login_file()
    fingerprint = None
    with contextlib.suppress(*_LOGIN_READ_ERRORS):
        stat = path.stat()
        fingerprint = (stat.st_mtime_ns, stat.st_size, _oauth_section(path).get('expiresAt'))
    return fingerprint


def login_connectors() -> bool:
    """True when the machine's Claude Code login can load claude.ai connectors: a refresh token is
    present and `user:mcp_servers` is among its scopes. False on a Mac (Keychain) or with no login."""
    section = {}
    with contextlib.suppress(*_LOGIN_READ_ERRORS):
        section = _oauth_section(login_file())
    scopes = section.get('scopes') or []
    refreshable = bool(section.get('refreshToken'))
    return refreshable and isinstance(scopes, list) and CONNECTOR_SCOPE in scopes


_NO_MARK = {'sig': None, 'at': 0.0, 'claimed': False}


def login_dead() -> bool:
    """True while a turn has found this exact login gone; a new login (a changed file) clears it."""
    marked = _LOGIN_DEAD.get('sig')
    if marked is not None and marked != _login_sig():
        _LOGIN_DEAD.update(_NO_MARK)
        marked = None
    return marked is not None


def login_first(settings: dict | None = None) -> bool:
    """Token mode, a token saved, and a connector capable login beside it that is not marked dead.

    Turns then use the login and keep the token as the fallback."""
    conf = _resolve(settings)
    has_token = che_do(conf) == TOKEN and bool(oauth_token(conf))
    return has_token and login_connectors() and not login_dead()


def _claim_recent_mark(moment: float) -> bool:
    """Take over, once, a mark the engine placed within the last _CLAIM_WINDOW_S seconds."""
    taken = False
    if login_dead() and not _LOGIN_DEAD.get('claimed'):
        age = moment - float(_LOGIN_DEAD.get('at') or 0)
        taken = 0 <= age <= _CLAIM_WINDOW_S
        if taken:
            _LOGIN_DEAD['claimed'] = True
    return taken


def note_login_failed(now: float | None = None, claim: bool = True) -> bool:
    """Account 1 had a turn refused because its sign-in is lost.

    If that turn used the login with the token behind it, the login is marked and the token takes
    the following turns: True. False when the token was the one refused, or there is no token; the
    caller then flags the card as usual.

    The refusal is reported twice: by the engine's own end-of-turn check (connect_health, any Claude
    turn, `claim=False`) and by the router (`claim=True`), which retries the turn on the token. The
    router may take over a mark the engine set a moment ago, a single time; a second refusal, now
    on the token, is not taken over."""
    moment = time.time() if now is None else now
    if not login_first():
        return bool(claim) and _claim_recent_mark(moment)
    _LOGIN_DEAD.update(sig=_login_sig(), at=moment, claimed=claim)
    return True


def token_took_over(now: float | None = None, within: float = 120.0) -> bool:
    """True when the token replaced a dead login within the last `within` seconds, so the failed
    turn can be run again right away on the same card."""
    marked_at = float(_LOGIN_DEAD.get('at') or 0)
    moment = time.time() if now is None else now
    return bool(marked_at) and 0 <= moment - marked_at <= within and login_dead()


# ---- Connect Claude: full sign-in, then the token (owner's choice) ----
# Both steps stay, in this order. Turns run on the full login (it brings connectors), so it goes
# first; claude.ai is then signed in already and the token step is a single click on Authorize.
# A single sign-in cannot yield both, since setup-token only gets `user:inference` (see above).
BACKUP_REMIND_AFTER_S = 15 * 60


def login_then_token(platform: str | None = None) -> bool:
    """True when Connect Claude does the full sign-in and then the token.

    Not on a Mac: the login is in the Keychain, its scopes are invisible to Naota, and the token
    remains the only route as before. Not where the card cannot run `setup-token` (no
    pseudo-terminal, i.e. Windows, where the token is pasted instead)."""
    import sys

    system = sys.platform if platform is None else platform
    if system != 'darwin':
        with contextlib.suppress(Exception):
            import claude_setup_token

            return claude_setup_token.supported()
    return False


def backup_missing(settings: dict | None = None) -> bool:
    """True when turns use the machine's connector capable login with no long-lived token behind it,
    so bots and background work stop the day the login expires. Read from the file, never a token.

    The API key mode is skipped even with an empty key: that card has no token button to point to."""
    conf = _resolve(settings)
    covered = che_do(conf) == API_KEY or bool(oauth_token(conf))
    return not covered and login_connectors()


# The reminder state is kept in settings (model.claude_backup_since / claude_backup_reminded) and not
# derived from the login file: the CLI rewrites that file on each access token refresh
# (claude_token_gate.py), and anything read from it would ring again after every refresh. `since` is
# set by the card's sign-in, or by the first check that sees no backup.
BACKUP_SINCE = 'claude_backup_since'
BACKUP_REMINDED = 'claude_backup_reminded'


def backup_remind_key(settings: dict | None = None, now: float | None = None) -> str:
    """Dedup key for the single "no backup token" notice, or '' when it is not due yet.

    Not due when it was already sent, a token exists, `since` is unset, or fewer than
    BACKUP_REMIND_AFTER_S seconds have passed (the owner may still be on step 2). Only offered
    where the card shows the button the notice mentions (login_then_token)."""
    conf = _resolve(settings)
    model = conf.get('model') or {}
    if model.get(BACKUP_REMINDED):
        return ''
    if not login_then_token() or not backup_missing(conf):
        return ''
    since = float(model.get(BACKUP_SINCE) or 0)
    if not since:
        return ''
    moment = time.time() if now is None else now
    if moment - since < BACKUP_REMIND_AFTER_S:
        return ''
    return 'claude-no-backup:%d' % int(since)


def backup_state_reset(model: dict, since: float = 0) -> None:
    """Re-arm the reminder: a fresh sign-in on the card (`since` = now), or a token saved or a
    disconnect (`since` = 0)."""
    for key in (BACKUP_REMINDED, BACKUP_SINCE):
        model.pop(key, None)
    if since:
        model[BACKUP_SINCE] = int(since)


def runs_on(settings: dict | None = None) -> str:
    """What account 1 uses for its turns right now: "login", "token" or "api_key"."""
    extra_env = env_cho_cli(_resolve(settings))
    if _API_KEY_ENV in extra_env:
        return 'api_key'
    return 'token' if TOKEN_ENV in extra_env else 'login'


def env_cho_cli(settings: dict | None = None) -> dict:
    """Extra environment for the `claude` process; {} leaves the CLI on its existing login.

    A key is returned only when `api_key` is chosen AND a key has been pasted. `api_key` with an
    empty field gives {}, falling back to the login instead of breaking every turn with an empty
    variable. `token` works the same way: the token goes down as CLAUDE_CODE_OAUTH_TOKEN, which the
    CLI prefers over its own login, and no saved token means the login. A login that brings
    claude.ai connectors takes precedence and the token backs it up (`login_first`)."""
    conf = _resolve(settings)
    chosen = che_do(conf)
    extra = {}
    if chosen == TOKEN:
        token = oauth_token(conf)
        if token and not login_first(conf):
            extra[TOKEN_ENV] = token
    elif chosen == API_KEY:
        key = api_key(conf)
        if key:
            extra[_API_KEY_ENV] = key
    return extra


def on_plan(settings: dict | None = None) -> bool:
    """True when Claude Code runs on the owner's plan (login or long-lived token) and not on a per
    token billed API key. API key mode without a saved key falls back to the login, so it counts."""
    return _API_KEY_ENV not in env_cho_cli(settings)


def canh_bao_neu_can(settings: dict | None = None) -> str:
    """The warning when background work is carried by the subscription plan, '' when not needed."""
    conf = _resolve(settings)
    if che_do(conf) == API_KEY:
        return ''
    import aux_engine

    background = aux_engine.read_spec(conf)
    if not aux_engine.is_claude(background):
        return ''
    import localefmt

    return localefmt.chu(CANH_BAO_SUBSCRIPTION, CANH_BAO_SUBSCRIPTION_EN)
