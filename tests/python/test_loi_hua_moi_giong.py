"""The empty-promise detector must catch EVERY way of speaking (mình / em / tôi).

    python tests/run.py loi_hua_moi_giong

Split out of `test_xung_ho.py`, which was removed because forms of address are
each user's own choice, not a system rule. This part was worth keeping since it
has nothing to do with that rule: `background_status.detect_promise` appends a
correction line when Naota promises something it will not do. A pattern that
only knew one voice ("em ... báo lại") would go quiet the moment the voice
changed, and nothing would complain.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

import background_status

failed_labels = []

# One sentence per voice and wording that must be flagged as a promise.
PROMISES = (
    'Ok, mình sẽ báo lại sau nhé',
    'Mình đang dò lại code, có kết quả mình báo ngay',
    'Bạn chờ mình chút nhé',
    'Xong mình báo lại',
    'Có kết quả em báo ngay',
    'Anh chờ em chút, em kiểm tra rồi báo lại',
    'Tôi sẽ báo lại sau khi xong',
)
PLAIN_REPORT = 'Doanh thu hôm nay 4,2 triệu, tăng 12% so hôm qua.'


def verify(label, passed):
    print(f'       {"ok  " if passed else "FAIL"} {label}')
    if not passed:
        failed_labels.append(label)


def is_flagged(sentence):
    return bool(background_status.detect_promise(sentence, 'vi'))


for sentence in PROMISES:
    verify(f'promise detected: {sentence[:40]!r}', is_flagged(sentence))

verify('a sentence with no promise gets no wrongful correction', not is_flagged(PLAIN_REPORT))

print()
if failed_labels:
    print(f'ĐỎ {len(failed_labels)} mục: ' + '; '.join(failed_labels[:4]))
    sys.exit(1)
print('Tất cả xanh.')
