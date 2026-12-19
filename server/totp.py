"""Two-factor login codes (TOTP, RFC 6238) for the NAOTA login gate.

Pure on purpose: only arithmetic and strings. Storing the secret and the recovery codes is the job
of `config.py`, and wiring this into the login gate is the job of `main.py`. Keeping config out of
here means the tests run offline and no new import cycle forms around `config`.

Why no library: TOTP is an HMAC-SHA1 over a 30-second counter, a couple of dozen lines that have
not moved since 2011. Pulling in a dependency for that would trade code we can read in full for
code we do not control, right at the front door.

Replay guard: `kiem()` returns the time step it matched. The caller must store that step and refuse
every step at or below it afterwards, otherwise a code someone glimpsed stays usable for the whole
90-second window."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
import sys
import unicodedata
from io import BytesIO
from urllib.parse import quote

CHU_KY: int = 30  # seconds per step; the RFC default and what every authenticator app assumes
SO_CHU_SO: int = 6
CUA_SO: int = 1  # accept one step of drift either way, so a phone clock up to 30s off still works

# Recovery code alphabet without 0, O, 1, I and L. People copy these codes from paper in a panic
# after losing a phone, so being easy to read matters more than being short.
_CHU_KHOI_PHUC = 'ABCDEFGHJKMNPQRSTUVWXYZ23456789'
SO_MA_KHOI_PHUC: int = 10

# Label pieces are capped in characters (not bytes). The workspace name appears twice in the URI,
# so a long one quickly pushes the QR to a version too dense for a phone camera to read off a
# monitor. 24 characters keeps the code scannable even when every letter carries a diacritic.
_LABEL_CHARS = 24


def sinh_secret(nbytes: int = 20) -> str:
    """A fresh base32 secret for an authenticator app (20 bytes = 160 bits, as RFC 4226 advises)."""
    raw = secrets.token_bytes(nbytes)
    return base64.b32encode(raw).decode('ascii').rstrip('=')


def _secret_bytes(secret: str) -> bytes:
    """Decode a secret the way users paste it: spaces, lower case and missing padding allowed."""
    compact = (secret or '').strip().replace(' ', '').upper()
    padding = '=' * (-len(compact) % 8)
    return base64.b32decode(compact + padding, casefold=True)


def buoc_hien_tai(at: float | None = None) -> int:
    """The time step that contains `at` (now when omitted)."""
    moment = time.time() if at is None else at
    return int(moment // CHU_KY)


def ma_cua_buoc(secret: str, step: int) -> str:
    """The numeric code for one time step: HOTP over the step counter, as RFC 6238 defines."""
    counter = max(0, int(step)).to_bytes(8, 'big')
    digest = hmac.new(_secret_bytes(secret), counter, hashlib.sha1).digest()
    start = digest[-1] & 0x0F  # dynamic truncation picks four bytes from here
    window = int.from_bytes(digest[start : start + 4], 'big')
    value = (window & 0x7FFFFFFF) % (10**SO_CHU_SO)
    return f'{value:0{SO_CHU_SO}d}'


def _digits_only(text) -> str:
    return ''.join(filter(str.isdigit, str(text or '')))


def kiem(
    secret: str,
    ma: str,
    *,
    buoc_da_dung: int = 0,
    at: float | None = None,
    drift: int = CUA_SO,
) -> int | None:
    """The step a valid code belongs to (the caller records it), or None for a wrong code."""
    # `buoc_da_dung` is the step of the last successful login. It and every earlier step are
    # refused, so a code that worked once cannot be replayed inside its window.
    typed = _digits_only(ma)
    usable = len(typed) == SO_CHU_SO and bool((secret or '').strip())
    centre = buoc_hien_tai(at)
    lowest = max(int(buoc_da_dung or 0) + 1, 0, centre - drift)
    steps = range(lowest, centre + drift + 1) if usable else ()
    matches = (step for step in steps if hmac.compare_digest(ma_cua_buoc(secret, step), typed))
    return next(matches, None)


# The Key Uri Format allows a percent-encoded UTF-8 label and the common apps (Google, Microsoft,
# 1Password, Bitwarden) show it correctly, so a person's real name keeps its diacritics. Only two
# things are dropped because they truly break the URI: control characters, and ':' which separates
# the issuer from the account name.
def _clean_label(text: str) -> str:
    """One otpauth label piece, NFC-composed, without control characters or ':'."""
    composed = unicodedata.normalize('NFC', str(text or ''))
    kept = [ch for ch in composed if ch != ':' and ch.isprintable()]
    return ''.join(kept).strip()


def _short_label(text: str, fallback: str) -> str:
    return _clean_label(text)[:_LABEL_CHARS].strip() or fallback


# `digits` and `period` are only written when they differ from the format's defaults (and the
# algorithm is always the default SHA1). Spelling out defaults adds nothing but length, and a
# longer string makes the QR denser, which is exactly what stopped phones from scanning it off a
# screen before.
def otpauth_uri(secret: str, ten_dang_nhap: str, ten_workspace: str = 'NAOTA') -> str:
    """The `otpauth://` string an authenticator app scans from a QR code or takes typed in."""
    issuer = _short_label(ten_workspace, 'Naota')
    account = _short_label(ten_dang_nhap, 'admin')
    label = quote(issuer + ':' + account, safe='')
    params = [f'secret={secret}', 'issuer=' + quote(issuer, safe='')]
    # The constants are read at call time: if someone changes them, the URI must say so, or the
    # app would quietly generate codes the server never accepts.
    for key, value, default in (('digits', SO_CHU_SO, 6), ('period', CHU_KY, 30)):
        if value != default:
            params.append(f'{key}={value}')
    return f'otpauth://totp/{label}?' + '&'.join(params)


# Drawn on the server so the 2FA secret does not pass through yet another client library. With no
# QR the screen falls back to showing the secret for manual entry: less convenient, same feature.
def qr_svg(text: str) -> str:
    """An SVG QR code for `text`, or '' when segno is not installed."""
    try:
        import segno
    except Exception:
        return ''
    out = BytesIO()  # segno writes bytes even for SVG, a StringIO raises TypeError
    try:
        # border=4 is the quiet zone the QR standard asks for; a solid white background keeps the
        # code readable on a dark theme; 8px modules are what a phone needs to read a monitor.
        symbol = segno.make(text, error='m')
        symbol.save(out, kind='svg', scale=8, border=4, dark='#111', light='#fff')
    except Exception as exc:  # noqa: BLE001 - a missing QR must not break turning 2FA on
        sys.stderr.write(f'[totp qr] không vẽ được QR: {type(exc).__name__}: {exc}\n')
        return ''
    return out.getvalue().decode('utf-8')


def _random_block(length: int) -> str:
    return ''.join(secrets.choice(_CHU_KHOI_PHUC) for _ in range(length))


# Without recovery codes, turning 2FA on sets a trap: lose the phone and the only way back in is
# editing settings.json over SSH, the very chore 2FA users want to avoid.
def sinh_ma_khoi_phuc(count: int = SO_MA_KHOI_PHUC) -> list[str]:
    """Recovery codes shaped 'ABCD-EFGH', for the day the phone is lost."""
    total = max(1, int(count))
    return ['-'.join((_random_block(4), _random_block(4))) for _ in range(total)]


def chuan_hoa_ma_khoi_phuc(typed: str) -> str:
    """Normalise how a recovery code was typed: 'abcd efgh', 'abcdefgh' -> 'ABCD-EFGH'."""
    letters = [ch for ch in str(typed or '').upper() if ch in _CHU_KHOI_PHUC]
    joined = ''.join(letters)
    if len(joined) != 8:
        return joined
    return joined[:4] + '-' + joined[4:]
