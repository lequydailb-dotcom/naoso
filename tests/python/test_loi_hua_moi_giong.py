"""The empty-promise detector has to recognise a promise in EVERY voice (mình / em / tôi).

    python tests/run.py loi_hua_moi_giong

This came out of `test_xung_ho.py`. That file was dropped because how a user wants to be addressed
is their own choice, not a system rule, but this part had nothing to do with that rule and stays:
`background_status.detect_promise` adds a correction line whenever Naota promises something it is
not going to do. A pattern that knew only one voice ("em ... báo lại") would stop firing as soon as
the voice changed, and no test would notice.
"""

import _paths  # noqa: F401  (puts server/ on sys.path before the server imports below)
import sys

import background_status

failures = []

# Each of these, in its own voice and wording, has to be flagged as a promise.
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
    mark = 'ok  ' if passed else 'FAIL'
    print(f'       {mark} {label}')
    if not passed:
        failures.append(label)


def flagged_as_promise(sentence):
    return bool(background_status.detect_promise(sentence, 'vi'))


for promise in PROMISES:
    verify(f'promise detected: {promise[:40]!r}', flagged_as_promise(promise))
verify(
    'a sentence with no promise gets no wrongful correction',
    not flagged_as_promise(PLAIN_REPORT),
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures[:4]))
    sys.exit(1)
print('Tất cả xanh.')
