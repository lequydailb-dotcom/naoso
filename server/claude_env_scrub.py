"""Every Claude Code turn starts with Naota's own secrets set to empty strings.

The Agent SDK launches `claude` with the whole server environment and only lets the options
override individual names. Without this, a `printenv` run by the agent could read the admin
password or a Naota token, and the value could end up in a transcript or a log. So each of those
names (the list comes from `child_env.blanked()`, see Harness2#37) is added to the options' env
with an empty value.

Why a separate module: `claude_sdk_engine.py` must stay byte for byte the source the native trial
path was qualified with (docs/superpowers/evidence/2026-10-25-m5-native-qualification-cli310.json).
Like claude_secret_hook.py, this therefore wraps `ClaudeSDK._options` from the outside.
`claude_cli` installs it wherever it builds a Claude engine, before the secret hook, which has to
remain the outermost wrapper. A qualified trial profile (`trial_profile`) builds its own options
and is not touched.
"""

from __future__ import annotations

_MARK = '_naota_env_scrub'


def add_to_options(opts):
    """Blank Naota's secrets in a built ClaudeAgentOptions, keeping all other overrides.

    Returns the same `opts` object (None, or anything without an `env`, passes through as is).
    """
    if opts is None or not hasattr(opts, 'env'):
        return opts
    import child_env

    empties = child_env.blanked()
    if not empties:
        return opts
    current = getattr(opts, 'env', None) or {}
    opts.env = {**current, **empties}
    return opts


def _already_wrapped(method) -> bool:
    """True when this scrub sits anywhere in the `__wrapped__` chain of `method`."""
    layer = method
    while layer is not None:
        if getattr(layer, _MARK, False):
            return True
        layer = getattr(layer, '__wrapped__', None)
    return False


def install() -> bool:
    """Wrap `ClaudeSDK._options` with the scrub, at most once however often it is called."""
    import claude_sdk_engine

    sdk = claude_sdk_engine.ClaudeSDK
    if _already_wrapped(sdk._options):
        return True
    build_options = sdk._options

    def scrubbed_options(self):
        built = build_options(self)
        if getattr(self, 'trial_profile', None) is not None:
            return built
        try:
            return add_to_options(built)
        except Exception:  # noqa: BLE001 - a failed scrub must never keep a turn from starting
            return built

    setattr(scrubbed_options, _MARK, True)
    scrubbed_options.__wrapped__ = build_options
    sdk._options = scrubbed_options
    return True
