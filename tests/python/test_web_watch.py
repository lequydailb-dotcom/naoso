"""Watching a web page without spending tokens (server/web_watch.py).

The idea comes from OpenMuse (page-diff.ts): each watch pass just downloads the page and compares
text, with no model call. These tests hold the details that make it usable in practice: relative
times are not reported, price changes are, Vietnamese price formats are read, retries back off on
errors, a watch pauses itself after 5 failures, duplicate alerts are suppressed, and private
network addresses are blocked.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

import web_watch as ww

SHOP_URL = 'https://shop.example/ao'


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- prices


@pytest.mark.parametrize(
    'text, want',
    [
        ('Giá 1.250.000đ', [(1250000.0, 'vnd')]),
        ('chỉ 1,25 triệu', [(1250000.0, 'vnd')]),
        ('1tr2 thôi', [(1200000.0, 'vnd')]),
        ('Giảm còn 250k', [(250000.0, 'vnd')]),
        ('Giá: 990.000 ₫', [(990000.0, 'vnd')]),
        ('2.000.000 VND', [(2000000.0, 'vnd')]),
        ('4.500.000 đồng', [(4500000.0, 'vnd')]),
        ('$12.99', [(12.99, 'usd')]),
        ('1,299.00 USD', [(1299.0, 'usd')]),
    ],
)
def test_doc_gia_kieu_viet_nam_va_usd(text, want):
    assert ww.parse_prices(text) == want


def test_nguong_va_gia_thap_nhat():
    assert ww.parse_threshold('1,5 triệu') == (1500000.0, 'vnd')
    assert ww.parse_threshold('$20') == (20.0, 'usd')
    assert ww.parse_threshold('1.000.000') == (1000000.0, None)
    assert ww.parse_threshold('rẻ thôi') is None
    page_text = 'Áo 1.250.000đ, quần 990.000đ, mũ $5'

    def cheapest_under(threshold):
        return ww.cheapest_below(page_text, ww.parse_threshold(threshold))

    assert cheapest_under('1 triệu') == (990000.0, 'vnd')
    # Different currencies are never compared with each other.
    assert cheapest_under('$10') == (5.0, 'usd')
    assert cheapest_under('900k') is None
    assert ww.fmt_price(990000.0, 'vnd') == '990.000đ'


# ---------------------------------------------------------------- page comparison


def test_thoi_gian_tuong_doi_khong_tinh_la_doi():
    masked = ww.without_relative_times('Đăng 3 phút trước, hôm qua, posted 2 hours ago, vừa xong')
    assert masked == 'Đăng <t>, <t>, posted <t>, <t>'
    diff = ww.diff_page(['Bình luận 3 phút trước', 'Áo đỏ'], ['Bình luận 10 phút trước', 'Áo đỏ'])
    assert ww.count_diff(diff) == 0


def test_doi_so_la_cap_nhat_con_lai_la_moi_va_da_xoa():
    before = ['Giá áo: 1.250.000đ', 'Sản phẩm A', 'Sản phẩm B']
    after = ['Giá áo: 990.000đ', 'Sản phẩm A', 'Sản phẩm C']
    diff = ww.diff_page(before, after)
    # A line whose only change is a number counts as updated, not as removed plus added.
    assert diff == {
        'added': ['Sản phẩm C'],
        'updated': ['Giá áo: 990.000đ'],
        'removed': ['Sản phẩm B'],
    }
    summary = ww.describe_diff(diff)
    assert 'Sản phẩm C' in summary and '990.000đ' in summary and 'Sản phẩm B' in summary


def test_html_thanh_chu_bo_script_style():
    title, text = ww.html_to_text(
        '<html><head><title>Shop</title><script>gia=1</script></head><body>'
        '<div>Giá <span>1.250.000</span>đ</div><style>x{}</style><p>Còn hàng</p></body></html>'
    )
    assert title == 'Shop'
    assert ww.page_lines(text) == ['Giá 1.250.000đ', 'Còn hàng']


WATCH_DEFAULTS = {
    'id': 'w_1',
    'title': 'Áo đối thủ',
    'url': SHOP_URL,
    'cond': 'change',
    'value': '',
    'interval_min': 60,
    'last_hash': '',
    'timeless_hash': '',
    'lines_json': '[]',
    'matched': 0,
    'alert_seq': 0,
    'checks': 0,
    'failures': 0,
    'fail_streak': 0,
}


def _w(**overrides):
    """A stored watch row with the given fields changed."""
    return {**WATCH_DEFAULTS, **overrides}


def _ap(watch, columns):
    """The watch row after the store applies `columns` to it."""
    return {**watch, **columns}


def test_canh_trang_doi_lan_dau_lam_moc_sau_do_chi_bao_khi_that_doi():
    watch = _w()
    columns, alert = ww.observe(watch, 'Shop', 'Áo đỏ\nGiá 1.250.000đ\nĐăng 3 phút trước')
    assert alert is None and columns['checks'] == 1  # first pass only records a baseline
    watch = _ap(watch, columns)
    columns, alert = ww.observe(watch, 'Shop', 'Áo đỏ\nGiá 1.250.000đ\nĐăng 9 phút trước')
    assert alert is None  # only the relative time moved
    watch = _ap(watch, columns)
    columns, alert = ww.observe(watch, 'Shop', 'Áo đỏ\nGiá 990.000đ\nĐăng 12 phút trước')
    assert alert and '990.000đ' in alert['body'] and alert['key'].startswith('watch:w_1:1:')
    watch = _ap(watch, columns)
    columns, next_alert = ww.observe(watch, 'Shop', 'Áo đỏ\nGiá 890.000đ\nĐăng 15 phút trước')
    assert next_alert and next_alert['key'] != alert['key']  # every change gets its own key


def test_canh_cum_chu_bao_mot_lan_khi_xuat_hien():
    watch = _w(cond='contains', value='Còn hàng')
    columns, alert = ww.observe(watch, '', 'Tạm hết hàng')
    assert alert is None
    watch = _ap(watch, columns)
    columns, alert = ww.observe(watch, '', 'Áo đỏ: CÒN HÀNG, giao trong ngày')
    assert alert and 'Còn hàng' in alert['title']
    watch = _ap(watch, columns)
    columns, alert = ww.observe(watch, '', 'Áo đỏ: còn hàng, giao trong ngày')
    assert alert is None  # still there: no repeat alert
    watch = _ap(watch, ww.observe(watch, '', 'Tạm hết hàng')[0])
    assert ww.observe(watch, '', 'Còn hàng rồi')[1]  # gone and back again: alert again


def test_canh_gia_duoi_nguong():
    watch = _w(cond='price_below', value='1 triệu')
    columns, alert = ww.observe(watch, '', 'Giá 1.250.000đ')
    assert alert is None
    columns, alert = ww.observe(_ap(watch, columns), '', 'Giá sốc 950.000đ')
    assert alert and '950.000đ' in alert['title'] and '1.000.000đ' in alert['title']


def test_loi_gian_dan_roi_tu_dung_va_bao_mot_lan():
    watch = _w()
    waits_min = []
    for _ in range(4):
        columns, alert = ww.after_failure(watch, 'Trang trả lỗi 503')
        assert alert is None
        waits_min.append(round((columns['next_at'] - columns['last_at']) / 60))
        watch = _ap(watch, columns)
    assert waits_min == [2, 4, 8, 16]
    columns, alert = ww.after_failure(watch, 'Trang trả lỗi 503')
    assert (
        columns['status'] == 'paused' and alert and alert.get('failed') and '503' in alert['body']
    )
    first_pause_key = alert['key']
    # Resumed, working for a while, then failing again: the next pause is reported too (new key).
    watch = _ap(watch, dict(columns, status='active', failures=0))
    watch = _ap(watch, ww.observe(watch, '', 'ok')[0])
    for _ in range(5):
        columns, alert = ww.after_failure(watch, 'timeout')
        watch = _ap(watch, columns)
    assert alert and alert['key'] != first_pause_key


# ---------------------------------------------------------------- address safety


@pytest.mark.parametrize(
    'url',
    [
        'http://127.0.0.1/',
        'http://localhost:7777/hub/mcp',
        'http://10.0.0.5/',
        'http://169.254.169.254/latest/meta-data/',
        'ftp://example.com/',
        'https://example.com:8443/',
        'file:///etc/passwd',
    ],
)
def test_chan_mang_noi_bo_va_dia_chi_la(url):
    with pytest.raises(ww.FetchError):
        ww.check_url(url)


# ---------------------------------------------------------------- the feature


def _feature(tmp_path, monkeypatch):
    """A WebWatchFeature on a temp store, with outgoing messages collected in a list."""
    monkeypatch.setattr(ww, 'check_url', lambda url: 'shop.example')
    outbox = []

    async def collect_send(chat, text, **kw):
        outbox.append({'chat': chat, 'text': text, **kw})
        return True, ''

    deps = ww.WebWatchDeps(
        state_dir=lambda: tmp_path,
        brain_root=lambda b: str(b),
        send=collect_send,
        channels=lambda: (False, 'bot Telegram chưa bật'),
    )
    return ww.WebWatchFeature(deps), outbox


def serve_pages(monkeypatch, pages, title=''):
    """Make ww.fetch return the next page of `pages` for every call."""
    page_iter = iter(pages)

    async def fake_fetch(url):
        return url, title, next(page_iter)

    monkeypatch.setattr(ww, 'fetch', fake_fetch)


def test_tao_kiem_tham_so_va_chong_trung(tmp_path, monkeypatch):
    feature, _ = _feature(tmp_path, monkeypatch)
    # Each of these returns an error message in position 1.
    assert feature.create('/b', SHOP_URL, 'contains', '')[1]  # no phrase given
    assert feature.create('/b', SHOP_URL, 'price_below', 'rẻ')[1]  # unreadable threshold
    assert feature.create('/b', SHOP_URL, 'gi-do')[1]
    watch, error = feature.create('/b', SHOP_URL, interval_min=1)
    assert (
        not error and watch['interval_min'] == ww.MIN_INTERVAL and watch['title'] == 'shop.example'
    )
    assert 'w_' in feature.create('/b', SHOP_URL)[1]  # same page and condition: duplicate
    assert not feature.create('/khac', SHOP_URL)[1]  # another brain may watch it too
    feature.store.close()


def test_canh_that_gui_bao_dung_nguoi_co_khoa_chong_trung(tmp_path, monkeypatch):
    feature, outbox = _feature(tmp_path, monkeypatch)
    serve_pages(monkeypatch, ['Giá 1.250.000đ', 'Giá 990.000đ'], title='Shop')
    watch, _ = feature.create('/b', SHOP_URL, owner_chat='web:s1', title='Áo')
    assert run(feature.tick()) == 1 and not outbox  # first pass: baseline only
    feature.store.update(watch['id'], next_at=0)
    run(feature.tick())
    assert len(outbox) == 1
    message = outbox[0]
    assert (
        message['chat'] == 'web:s1'
        and message['brain'] == '/b'
        and message['dedup'].startswith(f'watch:{watch["id"]}:1:')
    )
    assert message['viec']['kind'] == 'watch' and '990.000đ' in message['text']
    assert feature.store.get(watch['id'])['checks'] == 2
    feature.store.close()


def test_tom_tat_ai_chi_khi_bat(tmp_path, monkeypatch):
    feature, outbox = _feature(tmp_path, monkeypatch)
    prompts = []

    async def fake_summarize(prompt):
        prompts.append(prompt)
        return 'Đối thủ giảm giá 21%.'

    feature.deps.summarize = fake_summarize
    pages_by_suffix = {
        'a': iter(['Giá 1.250.000đ', 'Giá 990.000đ']),
        'b': iter(['Giá 1.250.000đ', 'Giá 990.000đ']),
    }

    async def fake_fetch(url):
        return url, '', next(pages_by_suffix[url[-1]])

    monkeypatch.setattr(ww, 'fetch', fake_fetch)
    plain, _ = feature.create('/b', 'https://shop.example/a', summarize=False)
    summarized, _ = feature.create('/b', 'https://shop.example/b', summarize=True)
    for _ in range(2):
        run(feature.check(plain['id']))
        run(feature.check(summarized['id']))
    # Exactly one model call, and only for the watch that asked for summaries.
    assert len(prompts) == 1 and 'DỮ LIỆU' in prompts[0]
    assert any('Đối thủ giảm giá 21%' in m['text'] for m in outbox)
    feature.store.close()


def test_loi_5_lan_thi_dung_va_bao_mot_lan(tmp_path, monkeypatch):
    feature, outbox = _feature(tmp_path, monkeypatch)

    async def failing_fetch(url):
        raise ww.FetchError('Trang trả lỗi 503')

    monkeypatch.setattr(ww, 'fetch', failing_fetch)
    watch_id = feature.create('/b', SHOP_URL)[0]['id']
    for _ in range(7):
        run(feature.check(watch_id))
    stored = feature.store.get(watch_id)
    assert stored['status'] == 'paused' and '503' in stored['last_error']
    assert len(outbox) == 1 and outbox[0]['viec']['status'] == 'blocked'
    assert run(feature.tick()) == 0  # paused: no more watching
    feature.control(watch_id, 'resume')
    resumed = feature.store.get(watch_id)
    assert resumed['status'] == 'active' and resumed['failures'] == 0
    assert feature.control(watch_id, 'delete')[0]['deleted'] and feature.store.get(watch_id) is None
    feature.store.close()


# ---------------------------------------------------------------- the naota_watch tool


def _plugin():
    plugin_path = ROOT / 'system' / 'plugins' / 'naota-watch' / 'plugin.py'
    spec = importlib.util.spec_from_file_location('naota_watch_plugin_t', plugin_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tool_naota_watch(tmp_path, monkeypatch):
    feature, _ = _feature(tmp_path, monkeypatch)
    monkeypatch.setattr(ww, '_CURRENT', feature)
    plugin = _plugin()

    class OwnBrain:
        vault_root = str(tmp_path / 'brain')

    class OtherBrain:
        vault_root = str(tmp_path / 'brain-khac')

    def call(args, context=OwnBrain):
        return run(plugin._chay(args, context()))

    created = call(
        {
            'op': 'create',
            'url': SHOP_URL,
            'condition': 'price_below',
            'value': '1 triệu',
            'chat_id': 'web:s1',
        }
    )
    assert created.startswith('Đã tạo mục theo dõi') and 'không tốn token' in created
    assert 'chưa có kênh ngoài' in created  # says plainly it will not reach the phone
    watch_id = created.split('Đã tạo mục theo dõi: ')[1].split(' ')[0]
    assert watch_id in call({'op': 'list'})
    assert 'Đã tạm dừng' in call({'op': 'pause', 'id': watch_id})
    # Another brain cannot touch it.
    assert call({'op': 'delete', 'id': watch_id}, OtherBrain).startswith('ERROR')
    assert 'Đã xoá' in call({'op': 'delete', 'id': watch_id})
    assert call({'op': 'create', 'url': SHOP_URL, 'condition': 'contains'}).startswith('ERROR')
    feature.store.close()


def test_khach_cua_bot_khong_thay_tool():
    import mcp_hub

    assert 'naota_watch' in mcp_hub.OWNER_ONLY_TOOLS


if __name__ == '__main__':
    import sys

    sys.exit(pytest.main([__file__, '-q']))
