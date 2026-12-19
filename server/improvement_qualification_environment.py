"""Loopback-only environment with a dummy key, for explicit qualification callers.

Nothing here turns on a startup protocol, registers a release, looks at a HOME directory,
talks to a provider or grants launch or account rights. Production validators still refuse
the two extra variables; only a separately scoped, authenticated qualification entry point
with its own empty storage may use them."""

import re

from improvement_native_protocol import _ENV_FIXED, _ENV_OPTIONAL, _ENV_PATHS, _text, _tree

_DUMMY_KEY = 'naota-native-qualification-dummy'
_KEY_VAR = 'ANTHROPIC_API_KEY'
_URL_VAR = 'ANTHROPIC_BASE_URL'
_EXTRAS = frozenset((_KEY_VAR, _URL_VAR))
_LOOPBACK = re.compile(r'http://127\.0\.0\.1:([1-9][0-9]{0,4})')
_HIGHEST_PORT = 65535


def _reject_environment():
    raise ValueError('qualification_environment_invalid')


def _endpoint(url):
    """Accept only `http://127.0.0.1:<port>` with a port from 1 to 65535."""
    found = _LOOPBACK.fullmatch(url) if type(url) is str else None
    if found is None or int(found.group(1)) > _HIGHEST_PORT:
        raise ValueError('qualification_endpoint_invalid')
    return url


def _checked_base(base):
    """Check a production base: exactly the required keys plus optional ones, fixed values intact."""
    _tree(base)
    if type(base) is not dict:
        _reject_environment()
    required = _ENV_PATHS | _ENV_FIXED.keys()
    keys = base.keys()
    if not (required <= keys and keys <= required | _ENV_OPTIONAL):
        _reject_environment()
    for name, setting in base.items():
        _text(setting)
        if name in _ENV_FIXED and setting != _ENV_FIXED[name]:
            _reject_environment()
    return dict(base)


def dummy_environment(base, *, endpoint):
    """A copy of a closed production base with only the local dummy key and URL added."""
    environment = _checked_base(base)
    environment[_KEY_VAR] = _DUMMY_KEY
    environment[_URL_VAR] = _endpoint(endpoint)
    return environment


def validate_dummy_environment(environment):
    """Check a whole serialized environment again from scratch, with no ambient fallback."""
    _tree(environment)
    if (
        type(environment) is not dict
        or not _EXTRAS <= environment.keys()
        or environment[_KEY_VAR] != _DUMMY_KEY
    ):
        _reject_environment()
    production = {name: setting for name, setting in environment.items() if name not in _EXTRAS}
    return dummy_environment(production, endpoint=environment[_URL_VAR])
