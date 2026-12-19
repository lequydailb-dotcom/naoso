"""The identity behind the current turn, as tool hooks see it (the `turn` key of
pre/post_tool_call).

Hooks used to get only `tool_name, args, mode, vault_root`. That left a plugin around an MCP
which serves each person under their OWN permissions (say a shop app where each staff member
sees only their own work) unable to know whom a chatbot turn was answering: the model reads
"[Display name] text", and a display name proves nothing.

Shape of `turn` (every read hands out a fresh copy, so one hook cannot change what the next
one gets):

    kenh: str, sender_id: str, chat_type: "private" or "group", chat_id: str, la_chu: bool

    kenh       the turn's channel: "zalo_personal", "telegram", "zalo", "dashboard", "cli"...
    sender_id  platform id of whoever sent THIS message, "" if unknown. Inside a group it is
               still that person, never the group.
    chat_type  "private" unless the platform reports a group, supergroup or channel
    chat_id    the conversation (in a group, the group id). Never a person.
    la_chu     True on the owner's own surfaces (dashboard, admin channels). A dedicated bot
               always gets False whatever its permission level, since it serves other people.

Resonance A1 keys, which the host fills only on a dashboard chat turn:

    session_id  stored chat session of the turn, "" anywhere else
    message_id  id of the user's message in that session, 0 if unknown
    agent       a dict of key, slug and config_version when the session is a chat with an
                assistant listed in the Resonance registry, otherwise None. The host works it out from the
                stored session row and the registry, never from model output.

`team_gate`: id of the tool gate for a Team Work/Help step (team_gate.py), "" otherwise. Set by
the team runner, never by the model; the hub uses it to pass one approved outside action.

`job`: "kanban:<task id>" while a Kanban worker runs, "" otherwise. Set by the task runner,
never by the model; once_ledger.py keys its once-only record of outside actions on it.

Without any turn (loops, engines that cannot pass the key yet) `turn` is None. A hook that
needs an identity has to treat None as "nobody", never as "the owner".

One source of truth, two ways in:
  - In-process engines (the API engines, plugin tools inside the Claude SDK) reach hub routes
    within the turn's own asyncio context, so hooks read the ContextVar as is.
  - CLI engines (Claude Code, Codex) reach the hub over HTTP from a child process, outside that
    context. The turn hands out an opaque random key (`issue_key`), the engine sends it in the
    `X-Naota-Turn` header and the hub looks it up (`resolve_key`). The header holds no identity
    itself: a forged, expired or absent key gives None, and a key ends with its turn.
"""

import contextlib
import contextvars
import re
import secrets
import threading
import time
from dataclasses import dataclass, field

HEADER = 'X-Naota-Turn'
# Codex accepts per-process header overrides via `-c`. The header name stays unquoted, as in
# mcp_hub.CODEX_VAULT_KEY: Codex would keep the quotes and send an invalid header.
CODEX_HEADER_KEY = 'mcp_servers.naota.http_headers.' + HEADER

# Only a backstop: `reset` drops a key when its turn ends; this caps the table should a turn die
# before its `finally`. Sized for a slow tool (the CLI tool timeout is one hour).
_KEY_TTL_S = 6 * 3600

_GROUP_TYPES = frozenset({'group', 'supergroup', 'channel'})

EXECUTION_FIELDS = (
    'team_id',
    'task_id',
    'step_id',
    'turn_id',
    'execution_id',
    'attempt',
    'role',
    'purpose',
    'job_revision',
    'cli_session_id',
    'cli_session_new',
)
IMPROVEMENT_EXECUTION_FIELDS = (
    'experiment_id',
    'trial_id',
    'case_id',
    'variant',
    'repeat',
    'attempt',
    'execution_id',
    'role',
    'purpose',
    'learning_origin',
    'cli_session_id',
    'cli_session_new',
)

_SHORT_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')
_SESSION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}')
_SESSION_KEYS = frozenset({'cli_session_id', 'cli_session_new'})
_OPERATION_KEYS = frozenset(
    {
        'experiment_id',
        'operation_id',
        'attempt',
        'execution_id',
        'role',
        'purpose',
        'learning_origin',
    }
)
_OPERATION_PURPOSE = {
    'improver': 'improve_propose',
    'semantic_reviewer': 'improve_evaluate',
    'composer': 'improve_compose',
}
_TRIAL_ORIGINS = ('trial', 'compose', 'qualification')
_TRIAL_COUNT_MAX = 1_000_000


@dataclass(slots=True, eq=False)
class _Binding:
    """One bound turn. `alive` turns False in `reset`: tasks started during the turn copy the
    context and keep this object afterwards, so a dead binding must read as no turn there and
    must never mint a key for a turn already over."""

    turn: dict
    keys: list = field(default_factory=list)
    alive: bool = True


@dataclass(slots=True, eq=False)
class Token:
    """Returned by `bind`; give it back to `reset` inside a `finally`."""

    _cv: contextvars.Token
    _binding: _Binding | None


_CURRENT: contextvars.ContextVar[_Binding | None] = contextvars.ContextVar(
    'naota_turn_context', default=None
)
# key -> (turn dict, expiry time)
_KEYS: dict = {}
# CLI engines also build their argv on worker threads.
_LOCK = threading.Lock()


def _text(raw) -> str:
    return str(raw or '').strip()


def _count(raw) -> int:
    """A non-negative int, 0 for anything that is not a number."""
    number = 0
    with contextlib.suppress(TypeError, ValueError):
        number = int(raw or 0)
    return max(0, number)


def _agent(raw) -> dict | None:
    """The assistant of a turn, or None without a usable key."""
    named = isinstance(raw, dict) and bool(_text(raw.get('key')))
    if not named:
        return None
    return dict(
        key=str(raw['key']).strip(),
        slug=_text(raw.get('slug')),
        config_version=_count(raw.get('config_version')),
    )


def make(
    kenh,
    sender_id='',
    chat_type='',
    chat_id='',
    la_chu=False,
    *,
    session_id='',
    message_id=0,
    agent=None,
    authority_seq=None,
    provider='',
    team_gate='',
    job='',
    execution=None,
) -> dict:
    """Build a turn dict. `authority_seq` (Resonance A4) is the permission order the HOST read
    before the engine started, None when the turn belongs to no assistant. `provider` is the
    turn's engine, so a submission's record names what that engine can do. `team_gate` is the
    tool gate id of a team step (team_gate.py), "" outside one."""
    kind = _text(chat_type).lower()
    return dict(
        kenh=_text(kenh),
        sender_id=_text(sender_id),
        chat_type='group' if kind in _GROUP_TYPES else 'private',
        chat_id=_text(chat_id),
        la_chu=bool(la_chu),
        session_id=_text(session_id),
        message_id=_count(message_id),
        agent=_agent(agent),
        authority_seq=int(authority_seq) if authority_seq is not None else None,
        provider=_text(provider),
        team_gate=_text(team_gate),
        job=_text(job),
        execution=execution_metadata(execution),
    )


def _copy(turn: dict) -> dict[str, object]:
    """A copy one level deeper than dict(): `agent` and `execution` are nested dicts, and no
    hook may change what the next reader (the goal tool, another hook) gets."""
    clone = dict(turn)
    for nested in ('agent', 'execution'):
        if isinstance(clone.get(nested), dict):
            clone[nested] = dict(clone[nested])
    return clone


def _is_id(pattern: re.Pattern, raw) -> bool:
    return isinstance(raw, str) and pattern.fullmatch(raw) is not None


def _session_ok(meta: dict) -> bool:
    """The optional CLI session fields: an id of the right shape, and a bool "new" flag that
    only comes with an id."""
    session = meta.get('cli_session_id')
    if session is not None and not _is_id(_SESSION_ID, session):
        return False
    return 'cli_session_new' not in meta or (
        type(meta['cli_session_new']) is bool and bool(session)
    )


def _operation_ok(meta: dict) -> bool:
    """Metadata of one improvement operation (improver, reviewer or composer turn)."""
    present = set(meta)
    if not _OPERATION_KEYS <= present or present - _OPERATION_KEYS - _SESSION_KEYS:
        return False
    if not (_is_id(_SHORT_ID, meta['experiment_id']) and _is_id(_SHORT_ID, meta['operation_id'])):
        return False
    role = meta['role']
    return (
        type(role) is str
        and role in _OPERATION_PURPOSE
        and meta['purpose'] == _OPERATION_PURPOSE[role]
        and meta['learning_origin'] == 'compose'
        and meta['execution_id'] == 'improvement_operation:' + meta['operation_id']
        and type(meta['attempt']) is int
        and meta['attempt'] in (1, 2)
        and _session_ok(meta)
    )


def _bounded_count(raw) -> bool:
    return type(raw) is int and 1 <= raw <= _TRIAL_COUNT_MAX


def _trial_ok(meta: dict) -> bool:
    """Metadata of one solver run inside an improvement trial."""
    if meta.get('team_id'):
        return False
    names = ('experiment_id', 'trial_id', 'case_id', 'variant')
    if not all(_is_id(_SHORT_ID, meta.get(name)) for name in names):
        return False
    return (
        meta.get('execution_id') == 'improvement_trial:' + meta['trial_id']
        and meta.get('role') == 'solver'
        and meta.get('purpose') == 'improve_probe'
        and meta.get('learning_origin') in _TRIAL_ORIGINS
        and _bounded_count(meta.get('repeat'))
        and _bounded_count(meta.get('attempt'))
        and _session_ok(meta)
    )


def _subset(meta: dict, names) -> dict:
    return {name: meta.get(name) for name in names if name in meta}


def execution_metadata(value) -> dict | None:
    """Let only host identifiers into usage telemetry, never prompts or credentials."""
    allowed = None
    if isinstance(value, dict):
        if 'operation_id' in value:
            allowed = dict(value) if _operation_ok(value) else None
        elif value.get('experiment_id') or value.get('trial_id'):
            allowed = _subset(value, IMPROVEMENT_EXECUTION_FIELDS) if _trial_ok(value) else None
        elif value.get('team_id'):
            allowed = _subset(value, EXECUTION_FIELDS)
    return allowed


def from_meta(kenh, meta, la_chu: bool) -> dict[str, object]:
    """A turn from the `meta` of a channel message (the dict each poller builds: user_id,
    chat_id, chat_type). `user_id` is the sender, so a group message names a person.

    A `member_join` event is no message: its "sender" is the newcomer, who wrote nothing, while
    the turn runs over group history any member could have written. Acting as the newcomer
    would let a member plant a request and then add a manager to carry it out with the
    manager's rights, so a join turn names nobody: its `sender_id` stays empty."""
    fields = meta or {}
    who = '' if fields.get('member_join') else fields.get('user_id')
    return make(kenh, who, fields.get('chat_type'), fields.get('chat_id'), la_chu)


def bind(turn: dict | None) -> Token:
    """Make `turn` current until `reset`. Binding None means "no turn" on purpose: the hub does
    it for a request lacking a valid key, so it never picks up a surrounding turn."""
    binding = _Binding(_copy(turn)) if turn else None
    return Token(_CURRENT.set(binding), binding)


def _forget_keys(keys) -> None:
    with _LOCK:
        for key in keys:
            _KEYS.pop(key, None)


def reset(token: Token) -> None:
    """Undo `bind` and revoke every key the binding handed out, so a CLI child still running
    after the turn, such as a background command, can no longer act as that person."""
    binding, saved = token._binding, token._cv
    if binding is not None:
        binding.alive = False
        if binding.keys:
            _forget_keys(list(binding.keys))
    _CURRENT.reset(saved)


def _live_binding() -> _Binding | None:
    binding = _CURRENT.get()
    return binding if binding is not None and binding.alive else None


def current() -> dict | None:
    binding = _live_binding()
    return None if binding is None else _copy(binding.turn)


def issue_key() -> str | None:
    """An opaque key for the current turn, for engines reaching the hub over HTTP. A turn gets
    one key, reused when the engine asks again (a resume retry, say). None without a turn, in
    which case the engine sends no header."""
    binding = _live_binding()
    if binding is None:
        return None
    if not binding.keys:
        fresh = secrets.token_urlsafe(24)
        moment = time.time()
        snapshot = (_copy(binding.turn), moment + _KEY_TTL_S)
        with _LOCK:
            # Sweep keys of turns that died without reaching `reset`.
            for old in [old for old, (_turn, until) in _KEYS.items() if until < moment]:
                del _KEYS[old]
            _KEYS[fresh] = snapshot
        binding.keys.append(fresh)
    return binding.keys[0]


def resolve_key(key) -> dict | None:
    """The turn behind an `X-Naota-Turn` key, or None for anything a live turn of THIS process
    did not issue."""
    wanted = _text(key)
    entry = None
    if wanted:
        with _LOCK:
            entry = _KEYS.get(wanted)
    alive = entry is not None and entry[1] >= time.time()
    return _copy(entry[0]) if alive else None


def codex_override() -> str | None:
    """The `-c` value passing the current turn's key to a Codex process, None without a turn."""
    issued = issue_key()
    return None if issued is None else f'{CODEX_HEADER_KEY}="{issued}"'
