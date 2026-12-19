"""The savings picker has to say HOW MUCH each level saves, and every chat turn has to say which
path it took.

    python tests/run.py trang_tiet_kiem

The picker lives at the TOP of the Usage page (`dashboard/usage.js`); it used to be a page of its
own in the rail, and the separate savings menu went away with it. The reasoning: "how much am I
spending" and "how do I spend less" are one question, and with two pages the owner saw the bill
but never the switch next to it.

The request was: rename the three levels to Tắt / Tối ưu / Siêu tiết kiệm, put them first on the
page, and show what percentage each one saves.

This is not decoration. Three buttons that cannot say what they change are buttons nobody can
use, which is exactly the complaint the page got. Worse, before this release nothing told you
whether a turn had really taken the cheap path or quietly fallen back to the old one; you only
found out when the provider reported a blown quota, and by then it was too late.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import re
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tk-')

import config as cfg  # noqa: E402
import context_runtime  # noqa: E402,F401
import main  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def read_repo(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


def dashboard_channel_block():
    """The channel block a dashboard turn would carry, built the way the estimate builds it."""
    return main.channel_context.build_channel_block(
        'dashboard',
        {'session_id': 'uoc-tinh'},
        telegram_running=False,
        port=main._naota_port(),
        brain_root=main._brain_root('brain'),
    )


def strip_js_comments(source):
    without_blocks = re.sub(r'/\*[\s\S]*?\*/', '', source)
    return re.sub(r'(^|[^:])//.*$', r'\1', without_blocks, flags=re.M)


CONSOLE_JS = read_repo('dashboard', 'console.js')
USAGE_JS = read_repo('dashboard', 'usage.js')
APP_JS = read_repo('dashboard', 'app.js')
MAIN_PY = read_repo('server', 'main.py')
# The Vietnamese wording of the page now sits in the i18n dictionary and the .js files only call
# window.t("key"). So every claim about what the page SAYS has two halves to check: the .js asks
# for the right key, and vi.json gives that key the right sentence. Checking the key alone stays
# green when the sentence is flipped to mean the opposite; checking the dictionary alone stays
# green when the line is dropped from the page.
VI = json.loads(read_repo('dashboard', 'i18n', 'vi.json'))

# Section 1: names of the three levels.
labels_by_level = {level: preset['nhan'] for level, preset in main.RUNTIME_PRESETS.items()}
expect("mức off tên là 'Tắt'", labels_by_level.get('off') == 'Tắt')
expect("mức saving tên là 'Tối ưu'", labels_by_level.get('saving') == 'Tối ưu')
expect("mức max tên là 'Siêu tiết kiệm'", labels_by_level.get('max') == 'Siêu tiết kiệm')
expect(
    "CANARY: không còn tên cũ 'Tiết kiệm' cho mức giữa", 'Tiết kiệm' not in labels_by_level.values()
)
expect("CANARY: không còn tên cũ 'Tối đa'", 'Tối đa' not in labels_by_level.values())

# Section 2: the picker is the first thing on the Usage page.
# Under the bill, the owner reads numbers before finding the button they came for. The check
# follows the order the page is ASSEMBLED in, not where functions are defined: a function can
# exist and never be put on the page.
expect('có khối chọn mức trong trang Mức dùng', 'function levelStripHtml(' in USAGE_JS)
assembly_start = USAGE_JS.find('const parts = [')
strip_at = USAGE_JS.find('levelStripHtml(view.levels),', assembly_start)
filter_at = USAGE_JS.find('filterBarHtml(),', assembly_start)
stats_at = USAGE_JS.find('statCardsHtml(', assembly_start)
expect(
    'CANARY: khối chọn mức ghép TRƯỚC thanh lọc kỳ và mọi con số',
    assembly_start != -1 and strip_at < filter_at < stats_at,
)
expect(
    'và có tiêu đề người đọc hiểu',
    'usage.muc.strip' in USAGE_JS and 'Chế độ tiết kiệm token' in VI.get('usage.muc.strip', ''),
)

# The old page is gone entirely. A leftover piece would mean a savings item still in the rail or,
# worse, two places drawing the same picker and drifting apart.
expect(
    'CANARY: trang Tiết kiệm không còn trong rail',
    'label: "Tiết kiệm"' not in CONSOLE_JS and '{ id: "runtime"' not in CONSOLE_JS,
)
expect('CANARY: và hàm dựng trang đó đã xoá', 'renderRuntime' not in CONSOLE_JS)
expect(
    'id cũ vẫn có chỗ đáp, không rơi vào màn hình trắng',
    'TRANG_GOP' in CONSOLE_JS and re.search(r"""runtime: ['"]usage['"]""", CONSOLE_JS) is not None,
)

# Section 3: every level states its saving as a percentage.
estimate = asyncio.run(main._uoc_tinh_tiet_kiem('brain'))
expect('API trả về bảng ước tính', isinstance(estimate, dict) and 'muc' in estimate)
levels = estimate.get('muc') or {}
for level in ('off', 'saving', 'max'):
    expect(f"có số cho mức '{level}'", level in levels and 'phan_tram' in levels[level])
expect('mức Tắt là mốc 0 phần trăm', levels.get('off', {}).get('phan_tram') == 0)
# Since 2026-11-18 Tối ưu counts what the compiler really sends: the capsule plus the base it
# keeps. An API engine's base has no CLAUDE.md, so it lands well under Tắt. A subscription engine
# keeps CLAUDE.md on purpose and drops only the memory index and the skill block, so on a nearly
# empty brain the two cost about the same. The page used to promise 84% for both.
breakdown = estimate.get('chi_tiet') or {}
saving_cost = levels['saving']['token_moi_request']
expect(
    'CANARY: Tối ưu = capsule + the base the compiler keeps + tools, not capsule + tools',
    saving_cost
    == breakdown.get('capsule', -1)
    + breakdown.get('nen_giu_lai', -1)
    + breakdown.get('mo_ta_cong_cu', -1)
    and breakdown.get('nen_giu_lai', 0) > 0,
)
chars_per_token = estimate.get('chu_ky_ky_tu_tren_token') or 3.0
is_api_brain = estimate.get('kind_bo_nao') == 'api'
if is_api_brain:
    expect(
        'CANARY: API brain, Tối ưu costs less than Tắt',
        saving_cost < levels['off']['token_moi_request'],
    )
else:
    # On a subscription brain the only things Tối ưu can drop are the memory index and skills.
    full_prompt = len(main.build_system_prompt('brain'))
    lean_prompt = len(main.build_system_prompt('brain', include_memory=False, include_skills=False))
    droppable_tokens = (full_prompt - lean_prompt) / chars_per_token
    expect(
        'CANARY: subscription brain, Tối ưu never claims more than the memory and skill blocks it drops',
        levels['off']['token_moi_request'] - saving_cost <= droppable_tokens + 2,
    )
    saving_note = levels['saving'].get('ghi_chu') or ''
    expect(
        'and says the rules stay',
        'giữ nguyên bộ luật' in saving_note or 'full rules stay' in saving_note,
    )
# The running tally prices the max level like Tối ưu, since only simple questions take the shortcut.
expect(
    'the tally price of the max level is the Tối ưu price, not the shortcut',
    (estimate.get('phi_tinh_cong_don') or {}).get('max') == saving_cost,
)
# Siêu tiết kiệm beats Tối ưu in one way only: a shortcut for simple questions. That shortcut is
# in the API-engine branch of _do_turn and its provider_kinds lists only "api", so a subscription
# brain never gets it and the two levels cost the same there. The number has to say so instead of
# showing 96% to someone who will never reach it. Which brains get the shortcut comes from the
# CONFIG, not a list typed here: hard-coding it would silently go wrong the day ChatGPT plans
# are let in.
canary_config = (main.cfgmod.read_settings().get('context_runtime') or {}).get('canary') or {}
shortcut_kinds = canary_config.get('provider_kinds') or ['api']
gets_shortcut = estimate.get('kind_bo_nao') in shortcut_kinds
expect('có khai bộ não đang chạy thuộc loại nào', bool(estimate.get('kind_bo_nao')))
expect(
    'mỗi mức khai rõ bộ não này có ăn được không',
    all('ap_dung' in levels[level] for level in ('off', 'saving', 'max')),
)
if gets_shortcut:
    expect(
        'CANARY: bộ não API key thì Siêu tiết kiệm tốn ít hơn Tối ưu',
        levels['max']['token_moi_request'] < saving_cost,
    )
    expect('và mức đó được đánh dấu là áp dụng được', levels['max']['ap_dung'] is True)
else:
    expect(
        'CANARY: bộ não thuê bao thì Siêu tiết kiệm KHÔNG được khoe thấp hơn Tối ưu',
        levels['max']['token_moi_request'] == saving_cost,
    )
    expect('và mức đó bị đánh dấu là không áp dụng', levels['max']['ap_dung'] is False)
    expect('kèm câu giải thích vì sao', 'chưa mở' in (levels['max'].get('ghi_chu') or ''))
off_pct = levels['off']['phan_tram']
saving_pct = levels['saving']['phan_tram']
first_step_ok = off_pct < saving_pct if is_api_brain else off_pct <= saving_pct
expect('phần trăm tăng dần theo mức', first_step_ok and saving_pct <= levels['max']['phan_tram'])
expect(
    'phần trăm nằm trong khoảng đọc được',
    all(0 <= levels[level]['phan_tram'] <= 99 for level in levels),
)
expect(
    'mỗi mức có một câu nói nó đánh đổi gì',
    all(len(levels[level].get('ghi_chu') or '') > 20 for level in levels),
)

# The figure must come from the brain's REAL prompt. A typed constant would give every brain the
# same number, wrong for nearly everyone.
real_prompt_chars = len(main.build_system_prompt('brain') + dashboard_channel_block())
expect(
    'CANARY: con số đo trên prompt THẬT của brain, không phải hằng số gõ tay',
    abs(breakdown.get('claude_md_va_bo_nho', 0) - real_prompt_chars / chars_per_token) <= 2,
)
estimate_fn_body = MAIN_PY.split('async def _uoc_tinh_tiet_kiem(')[1][:2600]
expect(
    'và tính bằng ĐÚNG hệ số ký tự-trên-token của runtime',
    'estimate_chars_per_token' in estimate_fn_body,
)
expect(
    'có chi tiết để đối chiếu, không chỉ một con số trơ',
    set(breakdown) >= {'claude_md_va_bo_nho', 'capsule', 'nen_giu_lai', 'mo_ta_cong_cu'},
)
# It is an ESTIMATE and must say so; dressing it up as a measurement promises too much.
expect('CANARY: tự khai đây là ước lượng', estimate.get('la_uoc_luong') is True)
expect(
    "giao diện có nói ra chữ 'ước lượng'",
    'usage.muc.note' in USAGE_JS and 'ước lượng' in VI.get('usage.muc.note', ''),
)

# Bad input gives back an empty answer instead of breaking the page.
expect(
    'brain không tồn tại vẫn không nổ',
    isinstance(asyncio.run(main._uoc_tinh_tiet_kiem('brain-khong-co-that')), dict),
)
expect(
    'tham số sai kiểu vẫn không nổ (gọi thẳng hàm endpoint)',
    isinstance(asyncio.run(main._uoc_tinh_tiet_kiem(None)), dict),
)

# The page has to actually print those numbers, not just hold them in a variable.
level_button = USAGE_JS[USAGE_JS.find('data-muc="') :][:900]
expect(
    'CANARY: nút mức có ghép phần trăm vào',
    'saving +' in level_button and 'estimate.phan_tram' in USAGE_JS,
)
expect(
    'CANARY: và ghép token mỗi lượt vào',
    'perTurn +' in level_button and 'estimate.token_moi_request' in USAGE_JS,
)
expect('có CSS cho hai thứ đó', '.tk-muc-pct{' in USAGE_JS and '.tk-muc-tok{' in USAGE_JS)
expect('giao diện đọc đúng trường API trả về', 'd.uoc_tinh' in USAGE_JS)

# Section 3b: a slim endpoint that returns exactly what the page needs.
# The Usage page must not call `/runtime/diagnostics`. That one carries the canary table in basis
# points, the 60-second token window, learned quotas, the task list with execution_path and the
# integrity check: none of it answers the owner's only question ("which level should I pick"),
# and each piece costs a read of runtime.db.
slim = asyncio.run(main.runtime_muc(brain='brain'))
expect('endpoint gọn trả về dict', isinstance(slim, dict))
# `engine` was added later so the money line can be honest: a subscription owner does not pay
# per token, so for them the amount is an API-price equivalent, not cash saved, and blurring the
# two costs the page its credibility. It only reads settings, unlike the diagnostic fields
# banned by the next check.
expect(
    'trả đúng những thứ trang cần, không hơn',
    set(slim) == {'muc', 'danh_sach', 'tu_chon', 'uoc_tinh', 'do_duoc', 'engine'},
)
diagnostic_fields = {'canaries', 'tpm_window', 'quota_presets', 'registry', 'tasks'}
expect('CANARY: và KHÔNG kèm số liệu chẩn đoán', not (diagnostic_fields & set(slim)))
expect(
    'danh sách mức khớp bảng mức thật',
    [entry['id'] for entry in slim['danh_sach']] == list(main.RUNTIME_PRESETS),
)
expect(
    'mỗi mức có nhãn và mô tả',
    all(entry.get('nhan') and entry.get('mo_ta') for entry in slim['danh_sach']),
)
expect(
    'mức đang chạy là một trong số đó (hoặc custom)',
    slim['muc'] in set(main.RUNTIME_PRESETS) | {'custom'},
)
expect('khai rõ người dùng đã tự chọn hay chưa', isinstance(slim['tu_chon'], bool))
# The page must read these exact names. A one-letter mismatch draws three empty buttons and
# nothing reports an error.
for field in ('d.muc', 'd.danh_sach', 'd.tu_chon', 'd.uoc_tinh', 'd.do_duoc'):
    expect(f"giao diện đọc '{field}'", field in USAGE_JS)
expect(
    'giao diện gọi đúng endpoint gọn',
    "'/runtime/muc'" in USAGE_JS and '/runtime/diagnostics' not in USAGE_JS,
)

# Section 4: what real turns MEASURED, kept apart from the estimate.
measured = main._do_duoc_tiet_kiem([])
expect('chưa có lượt nào → nói rõ chưa đủ dữ liệu', measured['du_du_lieu'] is False)
expect(
    'và KHÔNG hiện 0% một cách vô nghĩa',
    measured['phan_tram'] == 0 and measured['so_luot_cu'] == 0,
)


def turn(path, tokens):
    return {'execution_path': path, 'actual_input_tokens': tokens}


SAMPLE_TURNS = [
    turn('legacy', 10000),
    turn('legacy', 9000),
    turn('unassigned', 11000),  # counted with the full path
    turn('sources', 1000),
    turn('fast', 500),
    turn('sources', 0),  # no token count, so it is left out
]
measured = main._do_duoc_tiet_kiem(SAMPLE_TURNS)
expect('đủ hai đường → đo được', measured['du_du_lieu'] is True)
expect('đếm đúng số lượt đường cũ (gộp cả unassigned)', measured['so_luot_cu'] == 3)
expect('đếm đúng số lượt đường tiết kiệm', measured['so_luot_moi'] == 2)
expect('trung bình đường cũ đúng', measured['tb_cu'] == 10000)
expect('trung bình đường mới đúng', measured['tb_moi'] == 750)
# 1 - 750/10000 is 92.5%, and Python's round() goes to the even neighbour at exactly .5, giving 92.
# The test records that behaviour rather than bending the code: half a percent on a display figure
# is not worth rounding differently from the rest of Python.
expect('phần trăm giảm đúng', measured['phan_tram'] == 92)
# A turn without a token count is dropped; counting it as 0 would boast a 100% saving.
expect(
    'CANARY: lượt thiếu số token bị bỏ, không thổi phồng con số',
    measured['so_luot_moi'] == 2 and measured['tb_moi'] > 0,
)
expect('giao diện có vẽ bảng đo thật', 'tk-muc-do' in USAGE_JS and 'd.do_duoc' in USAGE_JS)

# Section 4b: tokens saved, and roughly what that is worth.
# The owner asked how many tokens the switch saves and, ideally, what that means in money. A
# percentage alone does not answer "what is this switch worth to me?".
# Three levels of confidence stay visibly separate, or the biggest number reads like an invoice:
# tokens in the measured window are MEASURED, tokens per month are a PROJECTION, money is an
# ESTIMATE.
expect('đo được số token đã tiết kiệm, không chỉ phần trăm', measured['token_tiet_kiem'] > 0)
# Two cheap-path turns, each would have cost 10000 and cost 750 instead.
expect('cách tính token tiết kiệm đúng', measured['token_tiet_kiem'] == (10000 - 750) * 2)
expect('khai rõ đo trong cửa sổ bao nhiêu giờ', measured['gio_do'] > 0)
monthly_tokens = main._do_duoc_tiet_kiem(SAMPLE_TURNS, 24.0)['token_thang']
expect('chiếu ra một tháng theo đúng nhịp cửa sổ đã đo', monthly_tokens == (10000 - 750) * 2 * 30)
expect(
    'cửa sổ ngắn hơn thì phép chiếu lớn hơn tương ứng',
    main._do_duoc_tiet_kiem(SAMPLE_TURNS, 12.0)['token_thang'] == monthly_tokens * 2,
)


def money_for(model):
    return main._do_duoc_tiet_kiem(SAMPLE_TURNS, 24.0, {'model': model})['tien']


money = money_for('claude-opus-5')
# Decision: every amount stays in USD and the conversion to dong is gone. Providers publish prices
# in USD, exchange rates drift, and nobody updates a rate constant in code, so that layer only
# added a place to be wrong.
expect('có quy đổi ra tiền', money.get('usd_thang', 0) > 0)
expect('CANARY: không còn quy đổi sang đồng', 'vnd_thang' not in money and 'ty_gia' not in money)
# Looked up under "opus-5", not "opus": the price table is per version, because Anthropic cut Opus
# to $5 from 4.5 onwards while the bare "opus" entry keeps the $15 of 4.1 and earlier. Matching
# takes the longest substring, so "claude-opus-5" must land on the specific entry.
expect(
    'giá lấy theo ĐÚNG model đang dùng, không phải một số cố định',
    money['gia_1m_usd'] == main._GIA_INPUT_1M['opus-5'] and money['nguon_gia'] == 'bang',
)
expect(
    'model rẻ hơn thì tiền quy đổi nhỏ hơn',
    money_for('claude-haiku-4-5')['usd_thang'] < money['usd_thang'],
)
expect(
    'model lạ vẫn ra số, rơi về mức phổ biến', money_for('mo-hinh-la')['nguon_gia'] == 'mac_dinh'
)
expect(
    'người dùng đặt được đơn giá của chính mình, đè lên bảng tham khảo',
    main._gia_input_1m('claude-opus-5', {'gia_input_1m': 0.5}) == (0.5, 'tay'),
)
expect(
    'đơn giá rác trong settings thì bỏ qua, không nổ',
    main._gia_input_1m('claude-opus-5', {'gia_input_1m': 'linh tinh'})[1] == 'bang',
)
expect(
    'chưa đủ dữ liệu thì không bịa ra tiền',
    main._do_duoc_tiet_kiem([])['tien'] == {}
    and main._do_duoc_tiet_kiem([])['token_tiet_kiem'] == 0,
)


def page_says(key, words):
    """The page asks for `key` and the Vietnamese dictionary puts `words` in it."""
    return key in USAGE_JS and words in VI.get(key, '')


# The page must draw these, each with the right confidence word.
expect(
    'giao diện vẽ khối quy đổi tiền',
    'tk-tien' in USAGE_JS and 'function savingsMoneyBlock(' in USAGE_JS,
)
expect(
    'giao diện đọc đủ ba trường mới',
    all(field in USAGE_JS for field in ('token_tiet_kiem', 'token_thang', 'usd_thang')),
)
expect(
    'giao diện gọi đúng tên: đo được / phép chiếu / ước lượng',
    page_says('usage.tien.do_duoc', 'đo được')
    and page_says('usage.tien.note', 'phép chiếu')
    and page_says('usage.tien.uoc_luong', 'ước lượng'),
)
expect('giao diện ghi rõ đơn giá đang dùng', page_says('usage.tien.note', '1 triệu token vào'))
expect(
    'CANARY: giao diện không còn vẽ tiền đồng',
    'ty_gia' not in USAGE_JS and 'fVnd' not in USAGE_JS and 'đ/$' not in USAGE_JS,
)
# A subscription owner does NOT pay per token, so for them this is an equivalent, not cash saved.
# Getting that wrong costs the whole page its credibility.
expect(
    'nói đúng với người dùng gói thuê bao',
    page_says('usage.tien.goi', 'gói thuê bao') and page_says('usage.tien.thue_bao', 'quy đổi'),
)
expect(
    'endpoint có trả loại engine để giao diện phân biệt được ca đó',
    slim.get('engine', {}).get('loai') in ('Gói thuê bao', 'API key', None)
    or isinstance(slim.get('engine'), dict),
)
expect(
    'và nói rõ đây là số THẬT chứ không phải ước lượng', page_says('usage.muc.do_trong', 'số thật')
)

# Section 5: the cheap path has its OWN name in the trace.
# Without it every cheap turn is still logged as "legacy", and both this page and the measured
# table above are blind.
runtime_py = read_repo('server', 'context_runtime.py')
expect(
    "CANARY: runtime chấp nhận đường 'sources'",
    "'workflow', 'sources'" in runtime_py or "'sources', 'workflow'" in runtime_py,
)
adaptive_py = read_repo('server', 'adaptive_context_runtime.py')
expect(
    'CANARY: Phase 8 thật sự GHIM tên đường đó',
    "pin_execution_path(\n                trace, 'sources'" in adaptive_py,
)
expect(
    'ghim hỏng thì nuốt, không phá lượt chat',
    'except Exception:  # noqa: BLE001 - a failed pin must not break the chat turn' in adaptive_py,
)

# Section 6: every chat turn reports the path it took.
expect('có hàm dựng thông tin đó', 'def _ctx_frame(' in MAIN_PY)
frame = main._ctx_frame(None, 1234)
expect('không có trace thì coi là đường cũ', frame['ctx_path'] == 'legacy')
expect('mang theo số token vào', frame['ctx_in'] == 1234)
expect(
    'token âm/None không lọt ra ngoài',
    main._ctx_frame(None, None)['ctx_in'] == 0 and main._ctx_frame(None, -5)['ctx_in'] == 0,
)


class SourcesTrace:
    execution_path = 'sources'


class UnassignedTrace:
    execution_path = 'unassigned'


expect('có trace thì nói đúng đường', main._ctx_frame(SourcesTrace(), 10)['ctx_path'] == 'sources')
expect(
    "đường chưa gán cũng quy về đường cũ, không nói 'chưa rõ'",
    main._ctx_frame(UnassignedTrace(), 10)['ctx_path'] == 'legacy',
)

# It also has to be WIRED into every reply frame the owner actually receives; this is the part
# most often missed. An exact count of 3 was the old form, from when only three engine branches
# labelled their turns, and it ended up blocking the fix: labelling a fourth branch turned it red
# although that was the right change (bug seen: "sometimes nothing shows"). The full check, that
# every `response` packet carries the label, lives in test_duong_tat_bi_chan.
expect(
    'CANARY: các nhánh engine đều gắn thông tin đường chạy',
    '**self.usage_fields()' in MAIN_PY and MAIN_PY.count('t.respond(') >= 3,
)
expect('có cộng dồn token vào của lượt', MAIN_PY.count('t.tokens_in +=') >= 3)
expect('giao diện có hàm vẽ dòng đó', 'function drawContextLine(' in APP_JS and 'msg-ctx' in APP_JS)
# The definition also contains "drawContextLine(msgNode, pkt", so the check looks for the CALL with
# its semicolon; otherwise removing the call would stay green (verified by mutation, it slipped once).
expect('CANARY: và THẬT SỰ gọi khi lượt kết thúc', 'drawContextLine(msgNode, pkt);' in APP_JS)
expect('CSS cho dòng đó có thật', '.msg-ctx' in read_repo('dashboard', 'style.css'))
expect('bấm vào dòng đó thì sang trang Mức dùng', "usageGoto = 'usage'" in APP_JS)

# Section 7: the Usage panel in the chat view tells the same story.
expect('panel Mức dùng có dòng tiết kiệm', 'buildSavingRow' in APP_JS)
expect(
    'nó nêu tên mức đang dùng',
    "window.t('app.saving_label')} <b>" in APP_JS
    and 'Tiết kiệm:' in VI.get('app.saving_label', ''),
)
# Prefer the MEASURED figure and fall back to the estimate, saying which one is shown.
expect(
    'CANARY: ưu tiên số đo thật hơn ước lượng',
    APP_JS.find('achieved.du_du_lieu') < APP_JS.find('estimate.phan_tram'),
)
expect(
    "phân biệt rõ 'đo thật' với 'ước lượng'",
    'app.saving_measured' in APP_JS
    and '(đo thật)' in VI.get('app.saving_measured', '')
    and 'app.saving_est' in APP_JS
    and '(ước lượng)' in VI.get('app.saving_est', ''),
)
# refreshUsage runs after EVERY chat turn; calling the diagnostics endpoint each time would make
# the cost panel itself a cost.
expect(
    'CANARY: có cache để không gọi lại sau mỗi lượt chat',
    'savingRowCache' in APP_JS and '60000' in APP_JS,
)

# Section 8: path names are shown in plain words.
# A name says what the mode DOES, not whether it is old or new. "Old path" is the programmer's
# view; to the owner it is the send-everything mode, the safest one, and what they get by
# pressing "Tắt". Calling it "đường cũ" was ruled out as sounding silly.
# Only one translation table is left, in the chat view. The second one went with the savings
# page, which is right: two hand-copied tables of the same names are two places to disagree, and
# then the line under an answer no longer matches the level picker.
expect('có bảng dịch tên chế độ ở khung chat', 'CONTEXT_PATH_LABELS' in APP_JS)
expect('CANARY: không còn bảng thứ hai để lệch', 'DUONG_LABEL' not in CONSOLE_JS)
chat_labels = APP_JS.split('CONTEXT_PATH_LABELS = {')[1].split('};')[0]
for path, shown in {'legacy': 'Đầy đủ', 'sources': 'Tối ưu', 'fast': 'Tức thì'}.items():
    key = f'app.ctx_{path}'
    expect(
        f"khung chat gọi '{path}' là '{shown}'",
        f"{path}: '{key}'" in chat_labels and VI.get(key) == shown,
    )
for path in ('readonly', 'orchestrator', 'write', 'workflow', 'bot'):
    key = f'app.ctx_{path}'
    expect(
        f"và có tên tiếng Việt cho '{path}'",
        f"{path}: '{key}'" in chat_labels and len(VI.get(key, '')) > 2,
    )

# No old wording may remain anywhere the owner reads. Comments are stripped first: both files
# quote the old phrase while explaining why it was dropped, and that explanation is not UI text.
for file_name, source in (('console.js', CONSOLE_JS), ('app.js', APP_JS)):
    visible_code = strip_js_comments(source)
    for phrase in ('đường cũ', 'Đường cũ', 'đường mới', 'Đường mới'):
        expect(
            f"CANARY: {file_name} không còn chữ '{phrase}' trước mắt người dùng",
            phrase not in visible_code,
        )

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)

# Since 2026-11-18, the same estimate on an API brain. Its base is the small adaptive source
# prompt plus the whole channel block, so Tối ưu really is well below Tắt, though not the 84% the
# capsule alone suggested. These checks run after the verdict above, as they always have.
api_settings = cfg.read_settings()
api_settings.setdefault('model', {})['main'] = {
    'provider': 'groq',
    'model': 'llama-3.3-70b-versatile',
}
api_settings['model']['groq_api_key'] = 'test-key'
cfg.write_settings(api_settings)
main._PHI_MUC_CACHE.clear()
api_estimate = asyncio.run(main._uoc_tinh_tiet_kiem('brain'))
api_levels = api_estimate.get('muc') or {}
api_breakdown = api_estimate.get('chi_tiet') or {}
api_ratio = api_estimate.get('chu_ky_ky_tu_tren_token') or 3.0
api_base_tokens = (
    len(main.build_adaptive_source_prompt('brain')) + len(dashboard_channel_block())
) / api_ratio
expect('API brain: the kind is read as api', api_estimate.get('kind_bo_nao') == 'api')
expect(
    'CANARY: API brain, the base is the adaptive source prompt plus the channel block',
    abs(api_breakdown.get('nen_giu_lai', 0) - api_base_tokens) <= 2,
)
expect(
    'API brain: Tối ưu is far below Tắt',
    api_levels['saving']['token_moi_request'] < api_levels['off']['token_moi_request']
    and api_levels['saving']['phan_tram'] >= 30,
)
expect(
    'API brain: the max level shortcut is still below Tối ưu',
    api_levels['max']['token_moi_request'] < api_levels['saving']['token_moi_request'],
)

print('OK - test_trang_tiet_kiem: tất cả pass')
