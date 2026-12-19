"""Every channel but the web dashboard gets control blocks as plain text.

    python tests/run.py channel_ask

No network. What is covered: NAOTA_ASK turns into a numbered list, NAOTA_METRICS is removed
entirely (it once leaked into Telegram), and broken JSON never swallows the answer.
"""

import _paths  # noqa: F401
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-asktest-'))

import channel_context  # noqa: E402

failed = []


def check(label, passed) -> None:
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


def block(kind, body):
    if not isinstance(body, str):
        body = json.dumps(body, ensure_ascii=False)
    return '<!-- NAOTA_%s: %s -->' % (kind, body)


def question(text, *labels):
    return block('ASK', {'question': text, 'options': [{'label': x} for x in labels]})


def clean_of(text, marker):
    return '<!--' not in text and marker not in text


plain = channel_context.strip_control_blocks

# A question block comes out as the question followed by numbered options.
out = plain(
    'Doanh thu hôm nay 250k.\n\n'
    + block(
        'ASK',
        {
            'question': 'Xem kỳ nào?',
            'options': [{'label': 'Tuần này', 'desc': '7 ngày'}, {'label': 'Tháng này'}],
        },
    )
)
for label, needle in (
    ('ask: giữ câu trả lời', 'Doanh thu hôm nay 250k.'),
    ('ask: có câu hỏi', 'Xem kỳ nào?'),
    ('ask: đánh số 1', '1. Tuần này'),
    ('ask: đánh số 2', '2. Tháng này'),
):
    check(label, needle in out)
check('ask: không lộ khối thô', clean_of(out, 'NAOTA_ASK'))

# Metrics have no text form, so they must vanish (they used to show up in Telegram).
out = plain('Báo cáo xong.\n\n' + block('METRICS', [{'label': 'Doanh thu', 'value': '250k'}]))
check('metrics: biến mất sạch', clean_of(out, 'NAOTA_METRICS'))
check('metrics: giữ câu trả lời', out.strip() == 'Báo cáo xong.')

# Both kinds in a single answer.
out = plain(
    'Báo cáo.\n' + block('METRICS', [{'label': 'A', 'value': '1'}]) + '\n' + question('Chọn?', 'a')
)
check(
    'cả hai: metrics mất, ask thành danh sách',
    'Chọn?' in out and '1. a' in out and 'NAOTA_METRICS' not in out,
)

# Broken JSON: the junk block goes, the real answer stays.
out = plain('Câu trả lời thật.\n' + block('ASK', '{"question": hỏng rồi'))
check('json hỏng: giữ câu trả lời', out.strip() == 'Câu trả lời thật.')
check('json hỏng: không lộ khối thô', 'NAOTA_ASK' not in out)

# Five options: only the first four make it into the list.
out = plain(question('Chọn?', *'abcde'))
check('thừa lựa chọn: cắt còn 4', '5. e' not in out and '4. d' in out)

# Nothing to strip returns the text as is; empty input is safe.
untouched = 'Chỉ là câu trả lời.'
check('không khối: giữ nguyên', plain(untouched) == untouched)
check('text rỗng: không nổ', plain('') == '')
check('None: không nổ', plain(None) == '')

if failed:
    print(f'\nFAIL - {len(failed)} test: {failed}')
    sys.exit(1)
print('\nOK - test_channel_ask: tất cả pass')
