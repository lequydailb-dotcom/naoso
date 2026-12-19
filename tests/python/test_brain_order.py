"""How the brain list is ordered (server/brain_order.py).

python tests/run.py brain_order
"""

import sys

import _paths  # noqa: F401  (puts server/ on sys.path)
import brain_order as bo

failed_count = 0


def check(label, passed, detail=''):
    global failed_count
    print(('ok   ' if passed else 'FAIL ') + label + ('' if passed else '  ' + str(detail)))
    if not passed:
        failed_count += 1


def brain(name, label=None):
    return {'name': name, 'label': label or name}


def labels_of(rows):
    return [row['label'] for row in rows]


def names_of(rows):
    return [row['name'] for row in rows]


# The reported setup: folder names sort one way while the numbered labels say another.
BRAINS = [
    brain('Brain Default', '1-Tuấn Fernel'),
    brain('crypto', '3-Crypto - Wefi Deone'),
    brain('opc', '4-OPC'),
    brain('psc', '2-PSC Advisor'),
]

ordered = labels_of(bo.sort(BRAINS, []))
check(
    'with no saved order, labels sort the way a person reads them',
    ordered == ['1-Tuấn Fernel', '2-PSC Advisor', '3-Crypto - Wefi Deone', '4-OPC'],
    ordered,
)

mixed = [brain('a', '10-x'), brain('b', '2-y'), brain('c', 'Ảnh'), brain('d', 'an')]
ordered = labels_of(bo.sort(mixed, []))
check(
    'numbers by value, accents and case ignored', ordered == ['2-y', '10-x', 'an', 'Ảnh'], ordered
)

ordered = names_of(bo.sort(BRAINS, ['opc', 'Brain Default']))
check(
    'the saved order comes first, the rest by label',
    ordered == ['opc', 'Brain Default', 'psc', 'crypto'],
    ordered,
)

ordered = names_of(bo.sort(BRAINS, ['gone', 'psc']))
check(
    'a brain that no longer exists in the saved order is skipped',
    ordered[0] == 'psc' and len(ordered) == 4,
    ordered,
)

messy = ['a', 'a', '', '../x', 'x/y', '..', 'b', 5]
check(
    'clean drops paths, blanks and duplicates', bo.clean(messy) == ['a', 'b', '5'], bo.clean(messy)
)
check('clean refuses a non-list', bo.clean('abc') == [] and bo.clean(None) == [])
too_many = [str(i) for i in range(bo.MAX_ITEMS + 50)]
check('clean caps the list', len(bo.clean(too_many)) == bo.MAX_ITEMS)

if failed_count:
    print(f'FAIL - test_brain_order: {failed_count} loi')
    sys.exit(1)
print('OK - test_brain_order: tất cả pass')
