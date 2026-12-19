"""On Telegram and other text-only channels a NAOTA_CARD block is turned into plain text.

    python tests/run.py chat_cards

Also covers the chat recall block: it goes in front of the message the engine sees and is
removed again before anything is stored.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json

import channel_context  # noqa: E402
import chat_cards  # noqa: E402
import chat_recall  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def as_text(card):
    return chat_cards.card_to_text(json.dumps(card))


REVENUE_CHART = {
    'type': 'chart',
    'title': 'Doanh thu',
    'labels': ['T2', 'T3'],
    'series': [
        {'name': 'Tuần này', 'data': [1200000, 900000]},
        {'name': 'Tuần trước', 'data': [1000000, 950000]},
    ],
}
STATS_CARD = {'type': 'stats', 'items': [{'label': 'Đơn', 'value': '128', 'delta': '+12%'}]}
BUTTONS_CARD = {
    'type': 'buttons',
    'title': 'Duyệt?',
    'buttons': [{'label': 'Duyệt'}, {'label': 'Sửa'}],
}

# --- card_to_text, one card type at a time
chart_text = as_text(REVENUE_CHART)
check(
    'chart becomes one line per label',
    chart_text.startswith('**Doanh thu**')
    and '- T2: Tuần này 1.200.000 / Tuần trước 1.000.000' in chart_text,
)
check('stats become label: value (delta)', '- Đơn: **128** (+12%)' in as_text(STATS_CARD))
buttons_text = as_text(BUTTONS_CARD)
check('buttons become a numbered list', '1. Duyệt' in buttons_text and '2. Sửa' in buttons_text)
check(
    'broken or unknown card is empty',
    chat_cards.card_to_text('{bad') == '' and as_text({'type': 'html', 'x': 1}) == '',
)

# --- the card inside a whole reply, and what each channel prompt teaches
card_json = json.dumps(REVENUE_CHART, ensure_ascii=False)
reply = f'Tuần này tốt.\n<!-- NAOTA_CARD: {card_json} -->\nHết.'
plain = channel_context.strip_control_blocks(reply)
check(
    'strip turns the card into text',
    'NAOTA_CARD' not in plain and '- T3:' in plain and 'Hết.' in plain,
)
check(
    'prompt for the web chat explains cards',
    'NAOTA_CARD' in channel_context.build_channel_block('dashboard', {}),
)
# The owner's Telegram renders a buttons card as real tap buttons; charts and stats it cannot
# draw, so its prompt must only mention the buttons card.
telegram_prompt = channel_context.build_channel_block('telegram', {'chat_id': '1'})
check(
    'telegram prompt teaches buttons cards only',
    '"type":"buttons"' in telegram_prompt
    and 'chart' not in telegram_prompt
    and 'stats' not in telegram_prompt,
)

# --- the recall block
recall = chat_recall.block([{'title': 'Cũ', 'snippet': 'landing page nước mắm Phan Thiết màu cam'}])
check(
    'recall block stripped before titles and logs',
    chat_recall.strip_block(recall + 'câu thật') == 'câu thật',
)
untouched = '[SKILL: x]\n\nhỏi'
check('plain message untouched by strip', chat_recall.strip_block(untouched) == untouched)

main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check(
    'recall wired in front of the engine message',
    'user_message = chat_recall.block(related) + user_message' in main_src,
)
check(
    'persist strips the recall block',
    'user_message = chat_recall.strip_block(user_message)' in main_src,
)

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
