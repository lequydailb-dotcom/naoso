"""Bản chữ của một khối NAOTA_CARD, cho kênh không vẽ được thẻ.

Dashboard vẽ `<!-- NAOTA_CARD: {...} -->` thành biểu đồ, một hàng ô số hay các nút
(dashboard/chat-card.js). Telegram, Zalo và các kênh chữ khác nhận bản trơn này thay vào: biểu đồ
thành mỗi nhãn một dòng, ô số thành "nhãn: giá trị (chênh lệch)", nút thành danh sách đánh số để
người ta trả lời bằng số, giống cách khối NAOTA_ASK được hạ cấp."""

from __future__ import annotations

import json

MAX_POINTS = 24
MAX_ITEMS = 6
MAX_BUTTONS = 4
_MAX_SERIES = 3


def _fmt(v) -> str:
    """Số nguyên viết theo kiểu Việt (1.234.567); thứ khác để nguyên dạng chữ."""
    whole = int(v) if isinstance(v, float) and v.is_integer() else v
    if not isinstance(whole, int):
        return str(whole)
    return f'{whole:,}'.replace(',', '.')


def _chart_lines(card: dict) -> list:
    labels = [str(label) for label in card.get('labels') or []][:MAX_POINTS]
    series = [entry for entry in card.get('series') or [] if isinstance(entry, dict)][:_MAX_SERIES]
    if not (labels and series):
        return []
    several = len(series) > 1
    rows = []
    for index, label in enumerate(labels):
        values = []
        for entry in series:
            points = entry.get('data') or []
            if index >= len(points):
                continue
            name = str(entry.get('name') or '')
            prefix = f'{name} ' if several and name else ''
            values.append(prefix + _fmt(points[index]))
        rows.append(f'- {label}: ' + ' / '.join(values))
    return rows


def _stats_lines(card: dict) -> list:
    tiles = [
        tile for tile in card.get('items') or [] if isinstance(tile, dict) and tile.get('label')
    ]
    rows = []
    for tile in tiles[:MAX_ITEMS]:
        change = f" ({tile['delta']})" if tile.get('delta') else ''
        rows.append(f"- {tile['label']}: **{tile.get('value', '')}**{change}")
    return rows


def _button_lines(card: dict) -> list:
    labels = []
    for button in card.get('buttons') or []:
        if isinstance(button, dict):
            text = str(button.get('label') or '').strip()
            if text:
                labels.append(text)
    return [f'{number}. {text}' for number, text in enumerate(labels[:MAX_BUTTONS], 1)]


_RENDERERS = {'chart': _chart_lines, 'stats': _stats_lines, 'buttons': _button_lines}


def card_to_text(payload: str) -> str:
    """Chữ trơn cho một thẻ; "" khi JSON hỏng hay thẻ rỗng."""
    try:
        card = json.loads(payload)
    except Exception:
        return ''
    if not isinstance(card, dict):
        return ''
    render = _RENDERERS.get(card.get('type'))
    body = render(card) if render else []
    if not body:
        return ''
    title = str(card.get('title') or '').strip()
    heading = [f'**{title}**'] if title else []
    return '\n'.join(heading + body)
