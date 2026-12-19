"""When the fast voice lane falls back to the main brain, the owner must be told.

Run with `python tests/run.py lan_nhanh_roi_ve`.

Background: a report said that after a few updates the mic skipped the quick talking layer and
went straight to the reasoning one. The routing into the fast lane had not changed. What had
changed the experience without leaving any trace on screen was the fallback taken when the
voice brain fails: it printed to stderr and sent a `status` that "Naota is thinking..." at once
covered up. This file guards four layers:
  1. voice_brain keeps the latest error, clears it after a good run, and writes a notice that
     names the right brain.
  2. run_voice_turn posts a `system` bubble (which stays in the chat) in its except branch
     BEFORE calling run_turn, and the successful path clears the old error.
  3. GET /voice/options returns `last_error` so the Voice card in Settings can show it again.
  4. A mic message that does not take the fast lane is logged exactly ONCE per configuration.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import io
import json
import os
import re
import tempfile
from contextlib import redirect_stderr

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-voicefb-')

from fastapi.testclient import TestClient  # noqa: E402
import voice_brain  # noqa: E402
import main  # noqa: E402

LONG_DASHES = ('\u2014', '\u2013')
failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def has_long_dash(text):
    return any(dash in text for dash in LONG_DASHES)


def error_memory_and_notice():
    voice_brain.xoa_loi_lan_nhanh()
    check('chưa có lỗi thì loi_lan_nhanh_gan_nhat rỗng', voice_brain.loi_lan_nhanh_gan_nhat() == {})
    messy = RuntimeError('Chưa cài hoặc  chưa đăng nhập\nClaude Code (claude).')
    record = voice_brain.ghi_loi_lan_nhanh('claude', messy, now=1000.0)
    check('ghi lỗi: đúng provider', record['provider'] == 'claude')
    check(
        'ghi lỗi: nhãn là nhãn ở thẻ cài đặt',
        record['label'] == voice_brain.BRAIN_PROVIDERS['claude']['label'],
    )
    check(
        'ghi lỗi: gom khoảng trắng, không xuống dòng',
        record['error'] == 'Chưa cài hoặc chưa đăng nhập Claude Code (claude).',
    )
    check('ghi lỗi: có mốc giờ', record['at'] == 1000.0)
    check(
        'lỗi gần nhất đọc lại được',
        voice_brain.loi_lan_nhanh_gan_nhat()['error'] == record['error'],
    )
    voice_brain.ghi_loi_lan_nhanh('groq', 'x' * 1000)
    latest = voice_brain.loi_lan_nhanh_gan_nhat
    check('lỗi dài bị cắt', len(latest()['error']) <= 300)
    check('ghi lỗi mới thay lỗi cũ', latest()['provider'] == 'groq')
    voice_brain.xoa_loi_lan_nhanh()
    check('xoá xong thì rỗng', latest() == {})
    check('provider lạ vẫn có tên', voice_brain.ten_bo_nao('bo-nao-la') == 'bo-nao-la')

    notice = voice_brain.cau_roi_ve_bo_nao_chinh(
        'antigravity', RuntimeError('Chưa cài Antigravity CLI (agy).')
    )
    check(
        'câu báo gọi đúng tên bộ não', voice_brain.BRAIN_PROVIDERS['antigravity']['label'] in notice
    )
    check('câu báo chép lại lỗi thật', 'Chưa cài Antigravity CLI (agy).' in notice)
    check('câu báo nói lượt này đi bộ não chính', 'bộ não chính' in notice)
    # The Voice card no longer has a voice-brain picker (it is chosen automatically), so the
    # place to fix things is the Models page.
    check('câu báo chỉ chỗ sửa (trang Models)', 'trang Models' in notice)
    check('câu báo không có gạch dài', not has_long_dash(notice))
    check(
        'lỗi rỗng vẫn ra câu đọc được',
        'không rõ lỗi' in voice_brain.cau_roi_ve_bo_nao_chinh('groq', ''),
    )
    # A bad model name points at the Model field of the Voice card; owners read the Models page
    # hint as "you were signed out".
    bad_model = RuntimeError(
        'invalid model selection (--model "gpt-6-luna"): model gpt-6-luna is not recognized'
    )
    notice = voice_brain.cau_roi_ve_bo_nao_chinh('antigravity', bad_model)
    check(
        'lỗi tên model: chỉ ô Model ở thẻ Giọng nói, không bảo vào trang Models',
        'Chọn lại model ở Cài đặt, Giọng nói, Nâng cao.' in notice and 'trang Models' not in notice,
    )


def run_voice_turn_speaks_before_falling_back():
    main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
    start = main_py.index('async def run_voice_turn(')
    stop = main_py.index('spoken, ui_action = voice_brain.parse_ui(reply)', start)
    voice_turn = main_py[start:stop]
    fallback = re.search(r'except Exception as exc:(.*?)await run_turn\(', voice_turn, re.S)
    check('nhánh except của run_voice_turn vẫn rơi về run_turn', fallback is not None)
    handler = fallback.group(1) if fallback else ''
    check('nhánh except NHỚ lỗi (ghi_loi_lan_nhanh)', 'voice_brain.ghi_loi_lan_nhanh(' in handler)
    check(
        'nhánh except gửi bong bóng `system` (ở lại khung chat) trước run_turn',
        '"type": "system"' in handler and 'cau_roi_ve_bo_nao_chinh(' in handler,
    )
    from_except_on = ''
    if fallback:
        from_except_on = voice_turn[voice_turn.index('except Exception as exc:') :]
    check(
        'đường trót lọt XOÁ lỗi cũ trước khi đọc marker',
        'voice_brain.xoa_loi_lan_nhanh()' in from_except_on,
    )


def options_endpoint_reports_last_error():
    client = TestClient(main.app, base_url='http://127.0.0.1:7777')
    voice_brain.xoa_loi_lan_nhanh()
    response = client.get('/voice/options')
    check('GET /voice/options 200', response.status_code == 200)
    options = response.json() if response.status_code == 200 else {}
    check('chưa lỗi: last_error là dict rỗng', options.get('last_error') == {})
    voice_brain.ghi_loi_lan_nhanh(
        'codex', 'Chưa kết nối ChatGPT (OAuth) ở trang Models.', now=2000.0
    )
    reported = client.get('/voice/options').json().get('last_error') or {}
    check(
        'có lỗi: last_error mang provider, label, error, at',
        reported.get('provider') == 'codex'
        and reported.get('label')
        and 'ChatGPT' in reported.get('error', '')
        and reported.get('at') == 2000.0,
    )
    voice_brain.xoa_loi_lan_nhanh()


def settings_card_and_translations():
    console_js = (ROOT / 'dashboard' / 'console.js').read_text(encoding='utf-8')
    check(
        'console.js vẽ last_error vào thẻ Giọng nói',
        re.search(r"const (\w+) = \w+\.last_error \|\| \{\},\s*\w+ = \$\('v2LastErr'\)", console_js)
        is not None,
    )
    for lang in ('vi', 'en'):
        strings = json.loads(
            (ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8')
        )
        template = strings.get('settings.v2_last_error', '')
        check(
            f'i18n {lang} có settings.v2_last_error đủ 3 chỗ trống',
            all(slot in template for slot in ('{brain}', '{error}', '{min}')),
        )
        check(f'i18n {lang} không có gạch dài', not has_long_dash(template))


def skipped_fast_lane_logged_once():
    main._LAN_NHANH_DA_BAO.clear()
    captured = io.StringIO()
    skipped = main._bao_lan_nhanh_bo_qua
    with redirect_stderr(captured):
        standard_first = skipped({'mode': 'standard', 'provider': ''})
        standard_again = skipped({'mode': 'standard', 'provider': ''})
        fast_without_brain = skipped({'mode': 'fast', 'provider': ''})
        unreadable = skipped(None)
        fast_with_brain = skipped({'mode': 'fast', 'provider': 'claude'})
    log = captured.getvalue()
    check('chế độ chuẩn: không đi làn nhanh', standard_first is True and standard_again is True)
    check('chế độ chuẩn: chỉ log MỘT lần', log.count('[voice lane]') == 3 and "'standard'" in log)
    check(
        'Làn nhanh nhưng chưa chọn bộ não: log nói đúng',
        fast_without_brain is True and 'chưa chọn bộ não giọng' in log,
    )
    check('không đọc được cài đặt: log nói đúng', unreadable is True and 'không đọc được' in log)
    check('Làn nhanh có bộ não: đi làn nhanh, không log', fast_with_brain is False)


error_memory_and_notice()
run_voice_turn_speaks_before_falling_back()
options_endpoint_reports_last_error()
settings_card_and_translations()
skipped_fast_lane_logged_once()

print()
if failures:
    print('FAIL:', len(failures), '->', '; '.join(failures))
    raise SystemExit(1)
print('OK - lan_nhanh_roi_ve_noi_ro')
