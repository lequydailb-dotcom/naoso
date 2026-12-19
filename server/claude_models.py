"""The LIVE list of Claude models for the `anthropic-cli` provider (the Claude Code plan).

This module used to BORROW the OAuth access token Claude Code keeps in
`~/.claude/.credentials.json` (or the macOS Keychain) to query `api.anthropic.com/v1/models`.
Anthropic forbids exactly that: a Free/Pro/Max plan token may be used only inside Claude Code
and Claude.ai. That path is gone for good, and no function here reads the user's credentials.

The only legitimate source of a live list left is `anthropic_api_key` in the settings. Without a
key the answer is None and the caller keeps the catalog in config.py. That catalog holds the four
aliases (opus/sonnet/haiku/fable) the CLI itself understands, and each alias always points at
the newest model of its line, so a machine without an API key can still pick new models; it just
does not see their full names."""

MODELS_URL = 'https://api.anthropic.com/v1/models'
_API_VERSION = '2023-06-01'
_PAGE_SIZE = 100
_TIMEOUT_S = 20


def aliases(ids):
    """The "always newest" aliases the CLI accepts (opus, sonnet, haiku, fable, ...).

    Derived from the live list itself, so a new model line gets its alias with no code change."""
    families = []
    for model_id in ids:
        vendor, _sep, rest = (model_id or '').partition('-')
        family, _sep, _rest = rest.partition('-')
        # An id needs at least three dash-separated parts, starting with "claude".
        well_formed = vendor == 'claude' and '-' in rest
        if well_formed and family.isalpha() and family not in families:
            families.append(family)
    return families


async def fetch_models(api_key=''):
    """Model ids, aliases first and full names after; None when no list could be fetched.

    None is the normal case, not a failure: most people run on a subscription plan without an
    API key. The caller then keeps the old catalog and the picker still has what it needs."""
    from httpx import AsyncClient

    secret = (api_key or '').strip()
    found: list = []
    if secret:
        headers = {'x-api-key': secret, 'anthropic-version': _API_VERSION}
        async with AsyncClient(timeout=_TIMEOUT_S) as client:
            reply = await client.get(MODELS_URL, params={'limit': _PAGE_SIZE}, headers=headers)
            reply.raise_for_status()
            listed = reply.json().get('data', [])
        found = [entry.get('id') for entry in listed if entry.get('id')]
    combined = aliases(found) + found
    return combined or None
