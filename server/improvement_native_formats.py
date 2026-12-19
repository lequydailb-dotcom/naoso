"""Pick an input format version from the exact profile the host pinned, never from a request.

The native versions are planned support only: choosing them does not qualify, register or
switch any runtime. Older profile versions keep the formats they always had."""

NATIVE_PROFILE_VERSION = 'claude-owned-images-v3'
# Format version per surface: (older profiles, the native profile).
_FORMATS = {'baseline': (1, 5), 'view': (3, 4), 'operation': (1, 2)}


def _native_pin_matches(pin) -> bool:
    from improvement_claude import ClaudeTrialAdapter, profile_hash

    # Building the adapter checks the whole configuration grammar; it starts no runtime and
    # touches no account, source or process.
    chosen = ClaudeTrialAdapter(pin).pin
    return (
        chosen['provider'] == 'anthropic-cli'
        and chosen['engine_id'] == 'claude-sdk'
        and chosen['profile_hash'] == profile_hash()
    )


def input_version(profile_pin, surface):
    """Input format version for `surface` under the pinned engine profile `profile_pin`."""
    if not (type(surface) is str and surface in _FORMATS):
        raise ValueError('native_input_surface_invalid')
    if type(profile_pin) is not dict:
        raise ValueError('native_input_profile_invalid')
    older, native = _FORMATS[surface]
    if profile_pin.get('profile_version') == NATIVE_PROFILE_VERSION:
        if _native_pin_matches(profile_pin):
            return native
        raise ValueError('native_input_profile_drift')
    return older
