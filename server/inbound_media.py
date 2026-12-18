"""What a turn says when a photo or file a person sent cannot be downloaded.

# Adapted from Hermes Agent (MIT, Nous Research): gateway/relay/media.py, gateway/relay/adapter_inbound_media.py

A channel adapter that fails to fetch an inbound attachment used to put the raw exception in the turn text
(`[image: HTTPStatusError: ... for url 'https://...']`). Two problems with that:

- The model got no plain instruction, so a customer bot could still answer as if it had seen the photo.
- The exception text can carry the download URL, and a Telegram file URL holds the bot token. That text lands in
  the model's turn, the stored conversation and the inbox.

`failed_note` is one fixed line per attachment, with no URL, file name, MIME type or error in it. The detail goes
to the server log only (`log_failure`), with secrets masked.
"""

from __future__ import annotations

import sys

import localefmt
from secret_redact import redact_secrets

_KIND_VI = {'image': 'ảnh', 'file': 'file', 'video': 'video', 'audio': 'tin thoại'}
_KIND_EN = {'image': 'a photo', 'file': 'a file', 'video': 'a video', 'audio': 'a voice message'}


def _kind(kind: str) -> str:
    k = str(kind or '').lower()
    if k in ('image', 'photo', 'ảnh', 'sticker'):
        return 'image'
    if k in ('video', 'video_note', 'reel'):
        return 'video'
    if k in ('audio', 'voice'):
        return 'audio'
    return 'file'


def failed_note(kind: str, channel: str, caption: str = '') -> str:
    """The fixed line the turn carries for one attachment that could not be downloaded, plus the caption the
    person typed with it (the caption is their own words, so it stays)."""
    k = _kind(kind)
    ch = str(channel or '').strip() or 'chat'
    note = localefmt.chu(
        f'[Người dùng gửi {_KIND_VI[k]} qua {ch} nhưng Naota KHÔNG tải về được nên chưa xem được nội dung. '
        'Đừng đoán và đừng nói là đã xem; báo là tải bị lỗi và nhờ họ gửi lại.]',
        f'[The user sent {_KIND_EN[k]} on {ch}, but Naota could NOT download it and has not seen what it contains. '
        'Do not guess or claim to have seen it; say the download failed and ask them to send it again.]',
    )
    cap = str(caption or '').strip()
    return note + ('\n' + cap if cap else '')


def log_failure(channel: str, kind: str, detail) -> None:
    """The real reason, for whoever reads the server log. Never shown to the model or the person."""
    if isinstance(detail, BaseException):
        detail = f'{type(detail).__name__}: {detail}'
    try:
        print(
            f"[{channel} inbound {_kind(kind)}] download failed: {redact_secrets(str(detail or ''))[:300]}",
            file=sys.stderr,
        )
    except Exception:  # noqa: BLE001 - logging must never cost the turn
        pass
