"""Control blocks turn into plain text on every channel except the web dashboard.

    python tests/run.py channel_ask

Offline. Covers: NAOTA_ASK becomes a numbered list, NAOTA_METRICS disappears completely
(regression for it leaking into Telegram), and malformed JSON never eats the answer.
"""

import _paths  # noqa: F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-asktest-'))

import channel_context  # noqa: E402

_fails = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def ask_block(payload):
    return f'<!-- NAOTA_ASK: {payload} -->'


def metrics_block(payload):
    return f'<!-- NAOTA_METRICS: {payload} -->'


def no_raw_marker(text, marker):
    return marker not in text and '<!--' not in text


to_text = channel_context.strip_control_blocks

# A question block becomes the question plus a numbered list of options.
rendered = to_text(
    'Doanh thu hôm nay 250k.\n\n'
    + ask_block(
        '{"question":"Xem kỳ nào?",'
        '"options":[{"label":"Tuần này","desc":"7 ngày"},{"label":"Tháng này"}]}'
    )
)
check('ask: giữ câu trả lời', 'Doanh thu hôm nay 250k.' in rendered)
check('ask: có câu hỏi', 'Xem kỳ nào?' in rendered)
check('ask: đánh số 1', '1. Tuần này' in rendered)
check('ask: đánh số 2', '2. Tháng này' in rendered)
check('ask: không lộ khối thô', no_raw_marker(rendered, 'NAOTA_ASK'))

# Metrics have no text form at all; they must vanish (they once leaked into Telegram).
rendered = to_text('Báo cáo xong.\n\n' + metrics_block('[{"label":"Doanh thu","value":"250k"}]'))
check('metrics: biến mất sạch', no_raw_marker(rendered, 'NAOTA_METRICS'))
check('metrics: giữ câu trả lời', rendered.strip() == 'Báo cáo xong.')

# Both kinds in one answer.
rendered = to_text(
    'Báo cáo.\n'
    + metrics_block('[{"label":"A","value":"1"}]')
    + '\n'
    + ask_block('{"question":"Chọn?","options":[{"label":"a"}]}')
)
check(
    'cả hai: metrics mất, ask thành danh sách',
    'NAOTA_METRICS' not in rendered and '1. a' in rendered and 'Chọn?' in rendered,
)

# Broken JSON: drop the junk block but keep the real answer.
rendered = to_text('Câu trả lời thật.\n' + ask_block('{"question": hỏng rồi'))
check('json hỏng: giữ câu trả lời', rendered.strip() == 'Câu trả lời thật.')
check('json hỏng: không lộ khối thô', 'NAOTA_ASK' not in rendered)

# More than four options: only the first four are listed.
five_options = ','.join('{"label":"%s"}' % letter for letter in 'abcde')
rendered = to_text(ask_block('{"question":"Chọn?","options":[' + five_options + ']}'))
check('thừa lựa chọn: cắt còn 4', '4. d' in rendered and '5. e' not in rendered)

# Nothing to strip: text comes back unchanged, and empty input is safe.
check('không khối: giữ nguyên', to_text('Chỉ là câu trả lời.') == 'Chỉ là câu trả lời.')
check('text rỗng: không nổ', to_text('') == '')
check('None: không nổ', to_text(None) == '')

if _fails:
    print(f'\nFAIL - {len(_fails)} test: {_fails}')
    sys.exit(1)
print('\nOK - test_channel_ask: tất cả pass')
