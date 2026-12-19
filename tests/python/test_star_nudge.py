"""The GitHub star invitation: when it shows, which greeting it uses, where the star count comes from.

    python tests/run.py star_nudge

No pytest and no network (the GitHub call is a stand-in). The agreed rules being pinned:

1. A heart reaction is the easiest moment to ask, so reason `heart` skips the usage threshold.
2. Other reasons only reach people who really use Naota (7 days, 3 active days, 20 chat turns),
   except milestones (round 50/100/... turns, 30/100/365 days), which are proof on their own.
3. No nagging: after showing, rest about a day; X waits 3 days; Later waits 7 days; six
   postponements end it; Given and Don't ask again end it for good. Opening it by hand always works.
4. The star count is never hard coded: read from GitHub, cached a day (an error is cached an
   hour), and the next milestone is computed.
5. The route accepts only known reasons and actions and stores the state in settings.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-star-')

import star_nudge  # noqa: E402

failures = []


def check(label, passed, detail=None):
    shown = '' if passed or detail is None else f'  [{detail}]'
    print(('PASS: ' if passed else 'FAIL: ') + label + shown)
    if not passed:
        failures.append(label)


NOW = 2_000_000_000.0
DAY = star_nudge.NGAY
FRESH = star_nudge.trang_thai({})
LIGHT_USE = {'turns': 2, 'first_ts': NOW - 3600, 'days': 1}
REAL_USE = {'turns': 25, 'first_ts': NOW - 9 * DAY, 'days': 4}


def moment(state, reason, usage, version='1', at=NOW):
    return star_nudge.chon_khoanh_khac(state, reason, usage, version, at)


# ---- 1. the next milestone ----
milestone_table = [
    (0, 100),
    (286, 300),
    (300, 400),
    (999, 1000),
    (1240, 1500),
    (4999, 5000),
    (7300, 8000),
    (23000, 25000),
]
for stars, expected in milestone_table:
    computed = star_nudge.moc_tiep(stars)
    check(f'moc_tiep({stars}) = {expected}', computed == expected, computed)
check(
    'goi_sao tính số còn thiếu',
    star_nudge.goi_sao(286) == {'stars': 286, 'milestone': 300, 'remaining': 14},
)
check('không có số thì không có khối số', star_nudge.goi_sao(None) is None)

# ---- 2. when to ask ----
check('thả tim: mời ngay cả người mới dùng', moment(FRESH, 'heart', LIGHT_USE) == ('heart', 0))
check('việc xong: người mới dùng thì chưa mời', moment(FRESH, 'work', LIGHT_USE) is None)
check('việc xong: dùng đủ lâu thì mời', moment(FRESH, 'work', REAL_USE) == ('work', 0))
already_given = dict(FRESH, state='done')
check(
    'tự mở: luôn được, cả khi đã tặng',
    moment(already_given, 'manual', LIGHT_USE) == ('manual', 0),
)
check('lý do lạ: không mời', moment(FRESH, 'spam', REAL_USE) is None)

# Opening the app: a turn milestone, a day milestone, a new version.
hundred_turns = {'turns': 130, 'first_ts': NOW - 2 * DAY, 'days': 2}
check(
    'tròn 100 lượt: mời (không cần đủ 7 ngày)',
    moment(FRESH, 'load', hundred_turns) == ('milestone', 100),
)
celebrated = dict(FRESH, turns_seen=100, seen_version='1')
check('cột mốc đã ăn mừng thì không lặp lại', moment(celebrated, 'load', hundred_turns) is None)
forty_days = {'turns': 30, 'first_ts': NOW - 40 * DAY, 'days': 12}
check(
    'tròn 1 tháng: mời',
    moment(dict(FRESH, turns_seen=0), 'load', dict(forty_days, turns=30)) == ('anniversary', 30),
)
seen_old_version = dict(FRESH, seen_version='0.323.0', turns_seen=0, days_seen=30)
upgraded_usage = dict(REAL_USE, turns=40, first_ts=NOW - 35 * DAY)
check(
    'bản mới (đã có phiên bản cũ ghi lại): mời',
    moment(seen_old_version, 'load', upgraded_usage, version='0.324.0') == ('update', 0),
)
check(
    "lần đầu thấy app không phải 'vừa cập nhật'",
    moment(dict(FRESH, seen_version=''), 'load', dict(REAL_USE, turns=40), version='0.324.0')
    is None,
)

# ---- 3. no nagging ----
just_shown = star_nudge.danh_dau_da_hien(FRESH, 'heart', 0, '1', NOW)
check('vừa hiện thì nghỉ ~1 ngày', moment(just_shown, 'heart', REAL_USE, at=NOW + 3600) is None)
check(
    'qua ngày thì mời lại được',
    moment(just_shown, 'heart', REAL_USE, at=NOW + DAY) == ('heart', 0),
)
opened_by_hand = star_nudge.danh_dau_da_hien(FRESH, 'manual', 0, '1', NOW)
check('tự mở không tính là đã hiện', opened_by_hand['shown_at'] == 0)
closed = star_nudge.ap_hanh_dong(FRESH, 'dismiss', NOW)
check(
    'đóng X: hỏi lại sau 3 ngày',
    closed['later_until'] == NOW + 3 * DAY and closed['state'] == '',
)
postponed = star_nudge.ap_hanh_dong(FRESH, 'later', NOW)
check('Để sau: hỏi lại sau 7 ngày', postponed['later_until'] == NOW + 7 * DAY)
check(
    'đang hoãn thì cả tim cũng không mời',
    moment(postponed, 'heart', REAL_USE, at=NOW + DAY) is None,
)
state = FRESH
for attempt in range(star_nudge.TOI_DA_HOAN):
    action = 'later' if attempt % 2 else 'dismiss'
    state = star_nudge.ap_hanh_dong(state, action, NOW)
check(f'hoãn {star_nudge.TOI_DA_HOAN} lần là thôi hẳn', state['state'] == 'never')
gave_star = star_nudge.ap_hanh_dong(FRESH, 'done', NOW)
check('Đã tặng: thôi hẳn', moment(gave_star, 'heart', REAL_USE, at=NOW + 99 * DAY) is None)
opted_out = star_nudge.ap_hanh_dong(FRESH, 'never', NOW)
check(
    'Đừng hỏi nữa: thôi hẳn',
    moment(opted_out, 'load', dict(REAL_USE, turns=600), at=NOW + 99 * DAY) is None,
)
check(
    'trạng thái hỏng đọc ra trung tính',
    star_nudge.trang_thai({'state': 'x', 'later_until': 'abc'})['state'] == ''
    and star_nudge.trang_thai('rác')['later_until'] == 0.0,
)

# ---- 4. star count: from GitHub, cached a day, errors cached an hour ----
cache_file = Path(tempfile.mkdtemp(prefix='naota-star-cache-')) / 'github_stars.json'
github_calls = []


def github_answers():
    github_calls.append(1)
    return 286


def github_offline():
    github_calls.append(1)
    raise OSError('mất mạng')


def count_at(at, fetch):
    return star_nudge.so_sao(cache_file, at, fetch)


check('lần đầu: hỏi GitHub', count_at(NOW, github_answers) == 286 and len(github_calls) == 1)
check(
    'trong ngày: dùng số đã nhớ, không hỏi lại',
    count_at(NOW + 3600, github_answers) == 286 and len(github_calls) == 1,
)
check(
    'qua ngày: hỏi lại', count_at(NOW + DAY + 1, github_answers) == 286 and len(github_calls) == 2
)
github_calls.clear()
cache_file.unlink()
check(
    'GitHub lỗi: không có số (không đoán)',
    count_at(NOW, github_offline) is None and len(github_calls) == 1,
)
check(
    'lỗi được nhớ 1 giờ: không hỏi lại ngay',
    count_at(NOW + 600, github_offline) is None and len(github_calls) == 1,
)
check('sau 1 giờ: thử lại', count_at(NOW + 3601, github_answers) == 286 and len(github_calls) == 2)
cache_file.write_text('rác', encoding='utf-8')
check('file nhớ hỏng: hỏi lại bình thường', count_at(NOW, github_answers) == 286)


# ---- 5. usage counted from the chat store ----
def forget_usage():
    star_nudge._DUNG_CACHE.update(at=0.0, v=None)


forget_usage()
queries = []


def chat_store_reader(sql, params=()):
    queries.append(sql)
    return [{'n': 42, 't0': NOW - 10 * DAY, 'd': 5}]


usage = star_nudge.dem_dung(chat_store_reader, NOW)
check(
    'đếm lượt, lượt đầu, số ngày',
    usage == {'turns': 42, 'first_ts': NOW - 10 * DAY, 'days': 5},
    usage,
)
check(
    'chỉ đếm tin người dùng gõ ở dashboard',
    "m.role = 'user'" in queries[0] and "'web'" in queries[0],
)
star_nudge.dem_dung(chat_store_reader, NOW + 60)
check('nhớ 10 phút, không quét bảng mỗi lần', len(queries) == 1)
forget_usage()


def broken_reader(*_args):
    raise RuntimeError('x')


check(
    'kho lỗi: coi như chưa dùng, không vỡ',
    star_nudge.dem_dung(broken_reader, NOW) == {'turns': 0, 'first_ts': 0.0, 'days': 0},
)

# ---- 6. the route ----
import time  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routes.star_nudge as star_route  # noqa: E402

settings = {}


def json_copy(value):
    return json.loads(json.dumps(value))


def read_settings():
    return json_copy(settings)


def update_settings(patch):
    settings.update(json_copy(patch))
    return settings


route_state = Path(tempfile.mkdtemp(prefix='naota-star-state-'))
# Seed the star cache with the real current time so the route never reaches GitHub during the
# test. A future timestamp counts as broken and triggers a network read; that once made this test
# see the real 287 stars instead of 286.
seeded = json.dumps({'n': 286, 'at': time.time()})
(route_state / 'github_stars.json').write_text(seeded, encoding='utf-8')
forget_usage()
app = FastAPI()
star_route.register(
    app,
    star_route.StarNudgeDeps(
        read_settings=read_settings,
        update_settings=update_settings,
        read_sql=lambda sql, p=(): [{'n': 0, 't0': None, 'd': 0}],
        state_dir=route_state,
        version=lambda: '0.324.0',
    ),
)
client = TestClient(app)


def ask(reason):
    return client.post('/star-nudge/check', json={'reason': reason})


def act(**body):
    return client.post('/star-nudge/action', **body)


invite = ask('heart').json()
check(
    'route: thả tim thì mời, kèm số sao thật',
    invite.get('show') is True
    and invite.get('kind') == 'heart'
    and invite.get('count') == {'stars': 286, 'milestone': 300, 'remaining': 14},
    invite,
)
check(
    'route: lần mời được ghi vào settings',
    settings.get('star_nudge', {}).get('shown_at', 0) > 0,
)
check('route: mời liền lần nữa thì không', ask('heart').json().get('show') is False)
check('route: lý do lạ bị từ chối', ask('x').status_code == 400)
check('route: hành động lạ bị từ chối', act(json={'action': 'x'}).status_code == 400)
check('route: thân không phải JSON bị từ chối gọn', act(content=b'abc').status_code == 400)
given = act(json={'action': 'done'}).json()
check(
    'route: Đã tặng được ghi',
    given.get('state') == 'done' and settings['star_nudge']['state'] == 'done',
    given,
)
check('route: tự mở vẫn được sau khi đã tặng', ask('manual').json().get('kind') == 'manual')


# ---- 7. the wording promises nothing that may change ----
def dictionary(language):
    path = ROOT / 'dashboard' / 'i18n' / f'{language}.json'
    return json.loads(path.read_text(encoding='utf-8'))


vietnamese = dictionary('vi')
english = dictionary('en')
star_keys_vi = {key for key in vietnamese if key.startswith('star.')}
star_keys_en = {key for key in english if key.startswith('star.')}
wording = ' '.join(vietnamese[key] for key in vietnamese if key in star_keys_vi).lower()
# A paid tier, and ads in the free tier, may come later; the only promise is a free version.
check("không hứa 'không quảng cáo'", 'quảng cáo' not in wording)
check("không hứa 'không thu phí'", 'thu phí' not in wording and 'không tốn' not in wording)
check("có câu 'luôn có một bản miễn phí'", 'luôn có một bản miễn phí' in wording)
check('vi và en đủ cặp khoá star.*', star_keys_vi == star_keys_en)
count_line = vietnamese['star.count']
check(
    'số sao không viết cứng trong lời mời (đọc từ GitHub qua {n}/{con}/{moc})',
    '286' not in wording and '{n}' in count_line and '{moc}' in count_line,
)

if failures:
    raise SystemExit(f'{len(failures)} FAIL')
print('OK')
