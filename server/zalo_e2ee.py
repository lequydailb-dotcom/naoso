"""Spot the ciphertext of end-to-end encrypted Zalo chats and show a sentence in its place.

Once a personal Zalo account was signed into Naota, one private chat showed lines such as
"AzMo6XoI2Qow1goSlQVA+XAu8TEhg5qq..." for every message, old or new. That chat had Zalo's
end-to-end encryption on: Zalo then sends each device the Signal-protocol ciphertext, and only
devices enrolled in the encryption hold the keys. naota-zalo signs in the way Zalo Web does, and
Zalo Web never receives those keys, so nothing here can decrypt the text. Once decoded, such a
line opens with a type byte (1 to 3), the version byte 0x33 and a protobuf field: the exact
layout of a Signal `PreKeySignalMessage` or `SignalMessage`.

Leaving the ciphertext alone also did damage: the bot got it as a customer message (and could
only guess), and the inbox read it as the customer asking for A.I. ("Có người gọi A.I. 2 lần...").
"""

import contextlib
import re
from base64 import b64decode

import localefmt

# Signal messages run well past 40 bytes, so a short word that happens to look like base64 is
# never one.
MIN_LEN = 60
_DECODED_MIN = 40
_BASE64_TEXT = re.compile(r'^[A-Za-z0-9+/]+={0,2}$')
# First protobuf key after the version byte: SignalMessage fields 1-4, PreKeySignalMessage 1-6.
_FIRST_FIELDS = frozenset({0x08, 0x0A, 0x12, 0x1A, 0x22, 0x28, 0x30})
_PROTOCOL_VERSIONS = frozenset({0x33, 0x44})
_TYPE_BYTES = frozenset({1, 2, 3})


def _decoded(candidate: str) -> bytes | None:
    padding = '=' * (-len(candidate) % 4)
    # binascii.Error, raised for bad padding, is a ValueError.
    with contextlib.suppress(ValueError):
        return b64decode(candidate + padding, validate=True)
    return None


def _signal_layout(blob: bytes) -> bool:
    """A version byte then a protobuf key, optionally behind a message type byte."""
    head = blob[1:] if blob[0] in _TYPE_BYTES and blob[1] in _PROTOCOL_VERSIONS else blob
    return head[0] in _PROTOCOL_VERSIONS and head[1] in _FIRST_FIELDS


def is_ciphertext(text: object) -> bool:
    """True when `text` is exactly one base64 Signal-protocol ciphertext, nothing more."""
    candidate = str(text or '').strip()
    shaped = len(candidate) >= MIN_LEN and _BASE64_TEXT.match(candidate) is not None
    blob = _decoded(candidate) if shaped else None
    return blob is not None and len(blob) >= _DECODED_MIN and _signal_layout(blob)


def placeholder() -> str:
    """The line the inbox shows instead of the ciphertext."""
    return localefmt.chu(
        vi='[Tin nhắn mã hoá đầu cuối: chỉ xem được trong app Zalo]',
        en='[End-to-end encrypted message: open the Zalo app to read it]',
    )
