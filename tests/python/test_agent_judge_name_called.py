"""The judge's rough gate must notice when the owner calls a member by NAME. No model is called.

    python tests/run.py agent_judge_name_called

Found while piloting a real model: once "Minh" lost its diacritics it became "minh", which is the
stop word "mình", so `prefilter` never saw "Minh ơi" (without an @) and the Minh assistant stayed
silent with `no_signal`. Names are now compared with diacritics kept, as whole words.
"""

import sys

from _paths import ROOT, SERVER  # noqa: E402,F401

import agent_judge as AJ  # noqa: E402

ANALYST = {'role_text': 'Phân tích số liệu bán hàng', 'name': 'Minh'}
COORDINATOR = {'role_text': 'Điều phối nhóm cửa hàng', 'name': 'Lan'}

failed_labels = []


def report(label, passed, detail=''):
    if passed:
        print('ok   ' + label)
        return
    print('FAIL ' + label + f'  -> {detail}')
    failed_labels.append(label)


def gate_features(text, member):
    """Features the rough gate extracts for one plain message addressed to someone else."""
    return AJ.prefilter(text, member, mentions=['x'])[1]


def calls_by_name(text, member):
    return gate_features(text, member).get('name_called') is True


def ignores_name(text, member):
    return 'name_called' not in gate_features(text, member)


def main():
    passed, features, reason = AJ.prefilter(
        '@Lan Minh ơi, con số bán ống nhựa tuần này tăng 400%.', ANALYST, mentions=['ag_lan']
    )
    report(
        "gọi 'Minh ơi' không @: qua cổng với name_called (trước đây là no_signal)",
        passed and features.get('name_called') is True and reason == '',
        (passed, features, reason),
    )
    report("viết hoa 'MINH' vẫn là gọi tên", calls_by_name('MINH kiểm giúp', ANALYST))
    report(
        "gõ không dấu 'minh oi' (đúng chữ của tên) vẫn là gọi tên",
        calls_by_name('minh oi kiểm giúp', ANALYST),
    )
    report(
        "'nhóm mình' KHÔNG phải gọi Minh (tên giữ dấu)",
        ignores_name('Kế hoạch của nhóm mình ổn rồi.', ANALYST),
    )
    report(
        "tên nằm trong từ khác ('Minhanh') không tính",
        ignores_name('Minhanh gửi hàng rồi.', ANALYST),
    )
    report("'lần' KHÔNG phải gọi Lan", ignores_name('Lần trước nhập hàng chậm.', COORDINATOR))
    report(
        'tên trống không khớp gì',
        AJ.name_called('Minh ơi', '') is False and AJ.name_called('x', None) is False,
    )
    report(
        'tin không gọi ai, không trùng vai: vẫn no_signal',
        AJ.prefilter('Hôm nay trời mưa to quá.', ANALYST, mentions=['x'])
        == (False, {}, 'no_signal'),
    )
    return 1 if failed_labels else 0


if __name__ == '__main__':
    sys.exit(main())
