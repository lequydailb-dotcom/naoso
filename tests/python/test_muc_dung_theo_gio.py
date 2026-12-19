"""Usage page, "last 24 hours" section: the three hourly views must add up.

    python tests/run.py muc_dung_theo_gio

The ask: make the Usage page "more useful" than a home-made token tracker. Three
series were added, each answering a question the old page could not:

1. `cua_so`: the 5-hour window total at EACH of the last 24 hours, to see whether usage is rising or
   falling against the mark (the declared cap, or else the highest level ever reached). Its last
   point has to equal `cua_so()` right now.
2. `gio_24`: tokens per hour split by provider, all 24 slots present even for idle hours.
3. `nhiet_7`: average tokens per day for each hour of the day over the last 7 COMPLETE days (today
   is still in progress and would drag the average down), divided by the number of days WITH usage."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import tempfile
from datetime import timedelta

tmp_root = tempfile.mkdtemp(prefix='naota-tg-')
os.environ['NAOTA_STATE_DIR'] = tmp_root
os.environ['NAOTA_CLAUDE_PROJECTS_DIR'] = os.path.join(tmp_root, 'claude-projects')
os.environ['NAOTA_CODEX_SESSIONS_DIR'] = os.path.join(tmp_root, 'codex-sessions')
os.makedirs(os.environ['NAOTA_CLAUDE_PROJECTS_DIR'], exist_ok=True)
os.makedirs(os.environ['NAOTA_CODEX_SESSIONS_DIR'], exist_ok=True)

import usage_index as ui  # noqa: E402
from datetime import datetime  # noqa: E402

failures = []


def expect(label, passed, note=None):
    detail = '' if passed or note is None else f'  [{note}]'
    print(('PASS: ' if passed else 'FAIL: ') + label + detail)
    if not passed:
        failures.append(label)


NOW = datetime(2026, 10, 26, 9, 30, tzinfo=ui._tz())


def at(day, hour):
    return NOW.replace(day=day, hour=hour, minute=0)


def record_usage(hour_start, tokens, provider='claude', turns=1):
    """Insert one hourly usage row straight into the index."""
    conn = ui._connect()
    try:
        conn.execute(
            'INSERT INTO file_hourly(path,hour,provider,tokens,turns) VALUES(?,?,?,?,?)',
            ('p', hour_start.strftime('%Y-%m-%dT%H'), provider, tokens, turns),
        )
        conn.commit()
    finally:
        conn.close()


# (day, hour, tokens, provider) and why each row is there.
USAGE_ROWS = [
    (26, 9, 1000, 'claude'),  # the current hour
    (26, 8, 2000, 'codex'),
    (26, 5, 4000, 'claude'),  # last hour still inside the 5-hour window (5,6,7,8,9)
    (26, 4, 8000, 'claude'),  # outside the 9 o'clock window, inside the 8 o'clock one
    (25, 10, 16000, 'api'),  # 23 hours ago: the first slot of gio_24
    (25, 9, 32000, 'claude'),  # 24 hours ago: outside gio_24
    # The 7 complete days before 26/10 are the 19th to the 25th; usage on 3 of them at 14:00.
    (20, 14, 3000, 'claude'),
    (22, 14, 3000, 'claude'),
    (24, 14, 3000, 'claude'),
    (18, 14, 99999, 'claude'),  # 8 days back: outside nhiet_7
]
for day, hour, tokens, provider in USAGE_ROWS:
    record_usage(at(day, hour), tokens, provider)

hourly = ui.theo_gio(5.0, now=NOW)

# ---- gio_24 ----
slots = hourly['gio_24']
expect('đủ 24 ô giờ', len(slots) == 24, len(slots))
expect('ô cuối là giờ hiện tại', slots[-1]['hour'] == '2026-10-26T09', slots[-1]['hour'])
expect('ô đầu là 23 giờ trước', slots[0]['hour'] == '2026-10-25T10', slots[0]['hour'])
expect(
    'ô đầu đếm token api vào cột api',
    slots[0]['api'] == 16000 and slots[0]['total'] == 16000,
    slots[0],
)
expect(
    'tách provider: giờ 8 là codex',
    slots[-2]['codex'] == 2000 and slots[-2]['claude'] == 0,
    slots[-2],
)
expect('giờ không dùng vẫn có ô, bằng 0', slots[-3]['total'] == 0)
expect(
    'token 24 giờ trước không lọt vào',
    sum(slot['total'] for slot in slots) == 1000 + 2000 + 4000 + 8000 + 16000,
)

# ---- cua_so ----
window = hourly['cua_so']
expect('cửa sổ 5 giờ có 24 điểm', len(window) == 24)
expect('điểm cuối = 9h + 8h + 5h (4h đã ra ngoài)', window[-1]['tokens'] == 7000, window[-1])
expect('điểm 8h ôm cả 4h', window[-2]['tokens'] == 2000 + 4000 + 8000, window[-2])
expect(
    'CANARY: điểm cuối khớp đúng cua_so() hiện tại',
    window[-1]['tokens'] == ui.cua_so(5.0, now=NOW)['tokens'],
)

# ---- nhiet_7 ----
heat = hourly['nhiet_7']
per_hour = heat['tb_moi_gio']
# Days with usage among the 7 complete days: the 20th, 22nd, 24th (at 14:00) and the 25th
# (at 9:00 and 10:00), so 4 days.
expect('đếm 4 ngày có dùng trong 7 ngày trọn', heat['so_ngay'] == 4, heat['so_ngay'])
expect('14h: 9000 chia 4 ngày có dùng', per_hour[14] == 2250, per_hour[14])
expect('9h chỉ tính hôm qua, không tính hôm nay đang dở', per_hour[9] == 8000, per_hour[9])
expect('giờ chỉ hôm nay có dùng thì bằng 0', per_hour[8] == 0 and per_hour[4] == 0)
expect('ngày thứ 8 trở về trước không tính', max(per_hour) < 99999)
expect('24 giờ trong ngày', len(per_hour) == 24)

far_future = ui.theo_gio(5.0, now=datetime(2030, 1, 1, 0, 0, tzinfo=ui._tz()))
expect(
    'kho không có gì trong khoảng: không vỡ, nhiet_7 0 ngày',
    far_future['nhiet_7']['so_ngay'] == 0
    and all(slot['total'] == 0 for slot in far_future['gio_24']),
)

# ---- Route: the reference mark is the declared cap, else the highest peak, and says which ----
main_src = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
route_match = re.search(r'@app\.get\("/usage/theo-gio"\)[\s\S]{0,1400}?return view\n', main_src)
expect('route /usage/theo-gio có', bool(route_match))
route_src = route_match.group(0) if route_match else ''
expect(
    'mốc: trần khai trước, đỉnh sau, có cờ loại',
    'tran_5h' in route_src
    and 'dinh_cua_so' in route_src
    and re.search(r'if ceiling:\s*\n\s*view\["moc"\] = \{[^}]*"loai": "tran"[^}]*\}\s*\n\s*else:', route_src) is not None
    and '"loai": "dinh"' in route_src
    and route_src.find('"loai": "tran"') < route_src.find('dinh_cua_so'),
)
expect(
    'route đăng ký sau star_nudge (bảng route chỉ dài thêm ở đuôi)',
    main_src.rfind('@app.get("/usage/theo-gio")') > main_src.rfind('star_nudge_routes.register'),
)

if failures:
    raise SystemExit(f'{len(failures)} FAIL')
print('OK')
