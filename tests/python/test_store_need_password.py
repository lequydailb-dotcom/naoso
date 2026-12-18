"""When no sign-in password exists, the Store says so instead of a bare "Sign in" (owner report 2026-11-17).

    python tests/run.py store_need_password      (no network)

Without a password a local install opens every page with no login. The Store is different: a pack
install runs third-party code inside the server, so it insists on a real session, and with no
password there can never be one. The old reply ("Sign in to Naota to manage packs.") therefore
locked the Store forever with no hint why. The refusal now sets `need_password` and names the page
where a password is set; an install that already has a password gets the old wording unchanged.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-store-pw-'))

import routes.packs as packs_routes  # noqa: E402

failed_names = []


def check(name, passed, detail=None):
    label = 'ok   ' if passed else 'FAIL '
    suffix = f'  [{detail}]' if not passed and detail is not None else ''
    print(label + name + suffix)
    if not passed:
        failed_names.append(name)


def store_refusal(has_password):
    """Ask the Store guard for its refusal while auth_enabled() is pinned to `has_password`."""
    config = packs_routes.cfgmod
    real_auth_enabled = config.auth_enabled
    config.auth_enabled = lambda: has_password
    try:
        response = packs_routes._tu_choi()
    finally:
        config.auth_enabled = real_auth_enabled
    return response.status_code, json.loads(response.body)


status, payload = store_refusal(False)
message = payload.get('error', '')
check(
    'no password: still refused with 401',
    status == 401 and payload.get('ok') is False,
    (status, payload),
)
check('no password: says need_password', payload.get('need_password') is True, payload)
check(
    'no password: the message points at the Account page',
    'Account' in message or 'Tài khoản' in message,
    payload.get('error'),
)

status, payload = store_refusal(True)
check('password set: still refused with 401', status == 401, status)
check(
    'password set: no need_password, so the page does not send people to set one again',
    payload.get('need_password') is False,
    payload,
)


def test_store_need_password():
    assert not failed_names, failed_names


if __name__ == '__main__':
    raise SystemExit(1 if failed_names else 0)
