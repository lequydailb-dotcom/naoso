"""Status chatter from a background step must never leak into the answer that is sent out.

What happened: the 07:01 gold price digest reached Telegram starting with
"The task has been started in the background. Waiting for results." The numbers were fine;
that sentence is what the model itself says while it waits on a background task. The event
reader in `antigravity_cli` collects text generously (anything that looks like assistant prose)
so a reply is never empty, and the two together glued the status line onto the digest's head.

The referee is `response` inside the `result` event, where `agy` carries the full final answer.
These checks guard one property: a stray HEAD can be trimmed, but the tail is never cut off.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-agychot-'))

from antigravity_cli import _chot_van, AntigravityCLI  # noqa: E402

failed_labels = []


def check(label, passed):
    print(('  OK   ' if passed else '  HỎNG ') + label)
    if not passed:
        failed_labels.append(label)


DIGEST = 'Giá vàng SJC sáng nay 82,1 triệu/lượng, tăng 300 nghìn so với hôm qua.'
STATUS_LINE = 'The task has been started in the background. Waiting for results.'
TAIL = ' Phần đuôi quan trọng.'


def delta(text):
    """A streamed chunk of assistant prose, as `agy` emits it."""
    return {
        'event': 'step_update',
        'step_update': {'step_type': 'agent_response', 'text_delta': text},
    }


def final_result(text):
    """The closing event that carries the whole answer."""
    return {'event': 'result', 'result': {'status': 'SUCCESS', 'response': text}}


def collect(events):
    """Feed events through the engine's `_doi_su_kien`, then settle the text like `query()`."""
    engine = AntigravityCLI(tag='test')
    pieces = []
    side_state = {}
    for event in events:
        engine._doi_su_kien(event, pieces, side_state)
    return _chot_van(''.join(pieces).strip(), side_state.get('toan_van', ''))


# Leading junk gets trimmed.
check(
    'cắt câu trạng thái nối trước bản tin (đúng ca)',
    _chot_van(STATUS_LINE + DIGEST, DIGEST) == DIGEST,
)
check(
    'cắt cả khi có xuống dòng ngăn giữa',
    _chot_van(STATUS_LINE + '\n\n' + DIGEST, DIGEST) == DIGEST,
)

# Nothing else may be trimmed by mistake.
check('gom trùng khít toàn văn thì giữ nguyên', _chot_van(DIGEST, DIGEST) == DIGEST)
check(
    'không có toàn văn (bản agy cũ, chỉ có delta) thì giữ nguyên chỗ gom',
    _chot_van(STATUS_LINE + DIGEST, '') == STATUS_LINE + DIGEST,
)
check('chỗ gom rỗng thì trả rỗng, không dựng câu trả lời từ hư không', _chot_van('', DIGEST) == '')
check(
    'CANARY: toàn văn bị CẮT NGẮN (chuỗi con giữa chừng) thì KHÔNG tin - giữ bản đầy đủ, '
    'thà thừa một dòng lạ còn hơn thiếu một đoạn không ai biết là đã mất',
    _chot_van(DIGEST + TAIL, DIGEST) == DIGEST + TAIL,
)
check(
    'chữ thừa nằm GIỮA thì giữ nguyên (không đủ căn cứ để đoán chỗ cắt)',
    _chot_van('A' + DIGEST + 'B', DIGEST) == 'A' + DIGEST + 'B',
)

# Wired through the real event reader.
check(
    'luồng thật: step_update trạng thái + step_update bản tin + result -> chỉ còn bản tin',
    collect([delta(STATUS_LINE), delta(DIGEST), final_result(DIGEST)]) == DIGEST,
)
check(
    'luồng thật: lượt ngắn CHỈ có result (không delta nào) vẫn ra chữ',
    collect([final_result(DIGEST)]) == DIGEST,
)
check(
    'luồng thật: không có result thì giữ nguyên phần đã gom (không mất câu trả lời)',
    collect([delta(DIGEST)]) == DIGEST,
)
check(
    'luồng thật: câu trả lời KHÔNG bị hiện hai lần khi result lặp lại toàn văn',
    collect([delta(DIGEST), final_result(DIGEST)]) == DIGEST,
)

legacy_call = AntigravityCLI(tag='test')._doi_su_kien(final_result(DIGEST), [])
check('CANARY: _doi_su_kien gọi được KHÔNG kèm chan (chữ ký cũ vẫn chạy)', legacy_call is not None)


print()
if failed_labels:
    print(f'{len(failed_labels)} test HỎNG: ' + ', '.join(failed_labels))
    sys.exit(1)
print('Tất cả test antigravity _chot_van đã qua.')
