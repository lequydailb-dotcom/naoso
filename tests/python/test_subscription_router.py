"""Bộ định tuyến ngữ cảnh (Phase 8) phải chạy cho người dùng gói thuê bao Claude và ChatGPT,
không riêng người dùng API key.

    python tests/run.py subscription_router

Lý do có file này: trước đây đường thuê bao bị khoá ở ba chỗ, chỗ nào cũng không báo gì.
  1. Cấu hình chỉ cho `provider_kinds: ["api"]`, nên Claude Code (cli) và Codex (oauth) bị loại
     ngay lúc chia canary với lý do "provider_kind_not_allowed".
  2. Mở cổng ra rồi thì `_quota()` vẫn trả None, vì gói thuê bao không có hạn mức token mỗi
     phút; thiếu hạn mức là đóng cửa, lượt nào cũng về legacy.
  3. Hai nhánh engine trong main.py gọi thẳng `_legacy_system_prompt()`, chưa bao giờ gọi
     prepare(). Kiểu lỗi "code đúng, test xanh, mà đường thật không dùng tới" đã gặp nhiều lần,
     nên ở đây có mục kiểm riêng chỗ nối.
Thêm một lỗi ngân sách: mức "Tiết kiệm" ghi hạn mức theo tên đường, trong khi ba đường Phase 8
đọc hạn mức từ `context_sources`, nên bấm mức xong không có gì thay đổi.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-sub-')

import adaptive_context_runtime as acr  # noqa: E402
import config as cfg  # noqa: E402
import limit_learner  # noqa: E402
import main  # noqa: E402
import model_limits  # noqa: E402

failed = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failed.append(name)


def read_server_file(name):
    return (ROOT / 'server' / name).read_text(encoding='utf-8')


def between(text, start_marker, end_marker):
    """Đoạn chữ từ start_marker tới trước end_marker."""
    tail = text[text.find(start_marker) :]
    return tail[: tail.find(end_marker)]


MAIN_SOURCE = read_server_file('main.py')
RUNTIME_SOURCE = read_server_file('adaptive_context_runtime.py')
DEFAULT_RUNTIME = cfg._DEFAULT['context_runtime']
subscription_quota = acr.AdaptiveContextCanary._subscription_quota
parse_sub = limit_learner.parse_subscription_limit
NOW = 1_700_000_000.0


def check_provider_gate():
    """Phần 1: cổng provider_kinds cho phép engine thuê bao."""
    for path in ('memory_canary', 'lazy_skill_canary'):
        allowed = set(DEFAULT_RUNTIME[path]['provider_kinds'])
        check(f"'{path}' nhận Claude Code (cli)", 'cli' in allowed)
        check(f"'{path}' nhận ChatGPT/Codex (oauth)", 'oauth' in allowed)
        check(f"'{path}' vẫn nhận engine API", 'api' in allowed)

    # Giữ conversation_state chỉ cho API là chủ ý: Claude Code (--resume) và Codex (exec resume)
    # đã tự nối hội thoại, thêm cửa sổ transcript vào prompt thì lịch sử bị gửi hai lần.
    check(
        'CANARY: conversation_state chỉ mở cho engine API, không cho engine tự resume',
        set(DEFAULT_RUNTIME['conversation_state_canary']['provider_kinds']) == {'api'},
    )

    # Cổng phải được FeaturePolicy đọc thật, không chỉ nằm trong cấu hình mặc định.
    policy = acr.FeaturePolicy.from_settings({'context_runtime': DEFAULT_RUNTIME}, 'memory_canary')
    check('FeaturePolicy lấy đúng provider_kinds từ settings', 'cli' in policy.provider_kinds)
    _allowed, _bucket, reason = policy.assigned('canary', 'phien-1', 'dashboard', 'cli')
    check('lúc chia canary, cli không còn bị loại', reason != 'provider_kind_not_allowed')


def check_subscription_budget():
    """Phần 2: ngân sách ngữ cảnh dành cho thuê bao."""
    check(
        'cấu hình mặc định có trần ngữ cảnh cho thuê bao',
        isinstance(DEFAULT_RUNTIME.get('subscription_context'), dict),
    )
    declared = DEFAULT_RUNTIME['subscription_context']
    window = int(declared.get('context_window') or 0)
    reserved = int(declared.get('reserved_output_tokens') or 0)
    check('trần ngữ cảnh lớn hơn 0', window > 0)
    check('có phần để dành cho câu trả lời', reserved > 0)

    budget = subscription_quota({'context_runtime': DEFAULT_RUNTIME})
    check('trần ngữ cảnh dựng thành ngân sách', isinstance(budget, dict))
    check(
        'ngân sách đầu vào bằng trần trừ phần để dành',
        budget['hard_input']
        == int(declared['context_window']) - int(declared['reserved_output_tokens']),
    )
    # Thuê bao không công bố hạn mức token mỗi phút. Điền một số nhỏ tự nghĩ ra là tự chặn mình
    # mà không ai biết vì đâu, nên rolling_tpm phải rộng tới mức không ràng buộc.
    check(
        'CANARY: rolling_tpm không phải số bịa ra, đủ rộng để không chặn',
        budget['rolling_tpm'] >= budget['hard_input'],
    )

    # Cấu hình sai thì trả None: không nổ giữa lượt chat, không đoán thay.
    broken_settings = [
        {},
        {'context_runtime': {}},
        {'context_runtime': {'subscription_context': 'abc'}},
        {'context_runtime': {'subscription_context': {'context_window': 'x'}}},
        {'context_runtime': {'subscription_context': {'context_window': 0}}},
        {
            'context_runtime': {
                'subscription_context': {'context_window': 10, 'reserved_output_tokens': 99}
            }
        },
    ]
    for broken in broken_settings:
        shown = json.dumps(broken, ensure_ascii=False)[:52]
        check(f'cấu hình sai {shown} → None, không đoán', subscription_quota(broken) is None)

    # Ngân sách này không dành cho engine API: nếu API dùng ké, admission sẽ cho qua request
    # đáng lẽ phải bị chặn vì vượt TPM thật.
    check(
        'CANARY: chỉ provider_kind cli/oauth mới dùng ngân sách thuê bao',
        'if budget is None and on_plan:' in RUNTIME_SOURCE
        and "provider_kind or '').strip().casefold() in ('cli', 'oauth')" in RUNTIME_SOURCE,
    )


def check_soft_over_budget():
    """Phần 3: thuê bao vượt ngân sách thì về legacy chứ không bị từ chối.

    Trần đó là số Naota tự đặt, không phải hạn mức nhà cung cấp. Dùng nó để từ chối lượt chat
    là quá tay: đặt nhầm thấp một lần là cả đường Claude Code chết mà không báo.
    """
    start = RUNTIME_SOURCE.find('quota_reason = context_compiler.quota_block_reason(report)')
    block = RUNTIME_SOURCE[start : start + 1600]
    check(
        'CANARY: thuê bao vượt ngân sách → về legacy, không reject',
        'if on_plan:' in block and "fallback('subscription_soft_over_budget')" in block,
    )
    check('nhánh reject của engine API vẫn giữ', "'reject',\n            quota_reason" in block)
    # Nhánh thuê bao phải đứng trước, không thì nhánh reject bắt mất.
    check(
        'nhánh thuê bao được xét trước nhánh reject',
        -1 < block.find('if on_plan:') < block.find("'reject',\n            quota_reason"),
    )


def check_real_path_wiring():
    """Phần 4: engine thuê bao thật sự đi qua Phase 8 (chỗ dễ bị quên nhất)."""
    check(
        'main.py có hàm dựng prompt cho engine thuê bao',
        'async def subscription_prompt(' in MAIN_SOURCE,
    )
    # Cắt theo thân hàm chứ không theo số ký tự: cửa sổ cố định sẽ trượt sang code khác khi
    # main.py đổi vài dòng, và các phép "không chứa" sẽ đúng sai vì lý do khác.
    body = MAIN_SOURCE.split('async def subscription_prompt(')[1]
    body = body[: body.find('\n    async def skills_head(')]
    check('cắt ra đúng thân hàm', 0 < len(body) < 4000)
    check('thân hàm gọi prepare() của Phase 8', '_get_adaptive_context().prepare,' in body)

    # Nền phải là build_system_prompt vì nó giữ CLAUDE.md (khoảng 21.500 ký tự luật của Naota).
    # Bản rút gọn bỏ CLAUDE.md để tiết kiệm thứ mà gói thuê bao vốn không tính tiền.
    owner_prompt = MAIN_SOURCE[MAIN_SOURCE.index('def _owner_prompt(') : MAIN_SOURCE.index('def legacy_prompt(')]
    check(
        'CANARY: nền vẫn là build_system_prompt (còn CLAUDE.md)',
        'self._owner_prompt(stable, include_memory=include_memory, include_skills=include_skills)' in body
        and 'build_system_prompt(' in owner_prompt,
    )
    # Dò lời gọi có dấu ngoặc: docstring có nhắc tên hàm rút gọn để giải thích vì sao không dùng.
    check(
        'CANARY: không gọi nền rút gọn bỏ CLAUDE.md',
        'build_adaptive_source_prompt(' not in body,
    )
    check(
        'Phase 8 lỗi thì về prompt cũ, lượt chat vẫn chạy',
        'return self.legacy_prompt(stable=stable), None' in body,
    )

    # Hai nhánh engine phải gọi hàm này; những lần trước hàm đúng nhưng không ai gọi.
    check(
        'CANARY: nhánh Claude Code gọi hàm thuê bao',
        't.subscription_prompt(\n        "cli"' in MAIN_SOURCE,
    )
    check(
        'CANARY: nhánh Codex gọi hàm thuê bao', 't.subscription_prompt("codex"' in MAIN_SOURCE
    )
    legacy_assign = '= t.legacy_prompt()'

    def branch_head(marker, size):
        return MAIN_SOURCE[MAIN_SOURCE.find(marker) :][:size]

    check(
        'nhánh Claude Code bỏ hẳn lệnh gán prompt cũ',
        legacy_assign not in branch_head('async def _turn_lane_claude(t):', 2000)
        and 't.subscription_prompt(' in branch_head('async def _turn_lane_claude(t):', 2000),
    )
    check(
        'nhánh Codex bỏ hẳn lệnh gán prompt cũ',
        legacy_assign not in branch_head('async def _turn_lane_codex(t):', 1000)
        and 't.subscription_prompt(' in branch_head('async def _turn_lane_codex(t):', 1000),
    )


def check_skill_mirror():
    """Phần 5: cờ tiết kiệm token không được tắt việc chép skill ra đĩa.

    include_skills chỉ quyết định có chèn khối ROUTER SKILL vào prompt. Bản chép skill trên đĩa
    là thứ Claude Code và Codex dùng để tự tìm skill; buộc hai việc vào một cờ thì bật tiết kiệm
    là mất skill native, và không có báo lỗi nào.
    """
    builder = between(MAIN_SOURCE, 'def build_system_prompt(', 'def build_adaptive_source_prompt(')
    check('CANARY: chép skill chạy không điều kiện', 'system_sync.mirror_skills(root)' in builder)
    check(
        'CANARY: chép skill không nằm dưới if include_skills',
        'if include_skills:\n            system_sync.mirror_skills' not in builder,
    )
    # Chỉ mục năng lực phải báo đúng số skill kể cả khi không có khối router; danh sách rỗng
    # khiến Naota tưởng mình chưa có skill rồi tạo lại.
    scan_call = 'skills = skill_router.list_skills(root'
    check(
        'CANARY: việc quét skill không phụ thuộc include_skills',
        'if include_skills' not in builder[: builder.find(scan_call)] and scan_call in builder,
    )
    check(
        'chỉ khối ROUTER SKILL dài là bị lược bỏ',
        'if include_skills:\n        try:\n            prompt += _skill_router_block(' in builder,
    )
    # Không gọi build_system_prompt() thật: nó đọc brains/ riêng của người dùng và còn ghi vào đó.
    check(
        'khối ROUTER SKILL đứng sau chỉ mục năng lực (bỏ phần dài, giữ phần ngắn)',
        builder.find('_naota_capability_summary(') < builder.find('_skill_router_block('),
    )


def check_limit_detection():
    """Phần 6: nhận ra thông báo hết lượt của gói thuê bao."""
    # Dạng máy đọc mà Claude Code in ra: thông báo|epoch.
    hit = parse_sub(f'Claude AI usage limit reached|{int(NOW) + 3600}', now=NOW)
    check('đọc được dạng máy của Claude Code', hit is not None and hit.engine == 'claude-code')
    check('mốc reset lấy đúng từ epoch', hit and int(hit.reset_epoch) == int(NOW) + 3600)

    hit = parse_sub("You've reached your usage limit. Resets in 2 hours 30 minutes.", now=NOW)
    check('đọc được dạng câu chữ', hit is not None)
    check(
        "'resets in 2 hours 30 minutes' cho ra đúng mốc reset",
        hit and abs(hit.reset_epoch - (NOW + 2 * 3600 + 30 * 60)) < 1,
    )
    check(
        'giữ lại nguyên câu nói về reset để hiện cho người dùng',
        hit and '2 hours 30 minutes' in hit.reset_text,
    )

    # Nhà cung cấp hay in dạng không có giới từ; thiếu mẫu này thì mất mốc reset duy nhất.
    hit = parse_sub(
        "You've hit your session limit · resets 12pm (UTC)", engine_hint='claude-code', now=NOW
    )
    check("đọc được 'hit your session limit'", hit is not None and hit.source == 'sub_session')
    check(
        "đọc được mốc 'resets 12pm' không giới từ",
        hit is not None and hit.reset_text == 'resets 12pm (UTC)',
    )
    # Nhưng chữ reset không kèm giờ thì không phải mốc reset, kẻo Naota báo câu vô nghĩa.
    hit = parse_sub(
        'Claude AI usage limit reached. Please reset your API key at console.anthropic.com', now=NOW
    )
    check('vẫn biết đây là hết lượt', hit is not None)
    check(
        "CANARY: 'reset your API key at console' không thành mốc reset",
        hit is not None and hit.reset_text == '',
    )

    # subscription_span cho biết câu báo nằm ở đâu, để tách "cả output là câu báo" khỏi "bài
    # viết có trích câu đó". Dùng cùng bộ mẫu với parse_subscription_limit.
    span = limit_learner.subscription_span("You've hit your session limit · resets 12pm (UTC)")
    check('câu báo đứng đầu chuỗi thì span bắt đầu ở 0', span is not None and span[0] == 0)
    span = limit_learner.subscription_span(
        'Bài viết: khi gặp thông báo "You have reached your session limit" thì bạn nên chờ.'
    )
    check('câu được trích giữa bài thì span nằm sâu bên trong', span is not None and span[0] > 20)
    check(
        'không có câu báo thì span là None',
        limit_learner.subscription_span('bài viết thường') is None,
    )

    hit = parse_sub('5-hour limit reached', now=NOW)
    check('nhận ra cửa sổ 5 giờ', hit is not None and hit.scope == '5 giờ')
    hit = parse_sub("You've reached your weekly limit", now=NOW)
    check('nhận ra cửa sổ tuần', hit is not None and hit.scope == 'tuần')

    hit = parse_sub("You've hit your usage limit.", engine_hint='codex', now=NOW)
    check('nhận ra hết lượt phía Codex', hit is not None and hit.engine == 'codex')
    # Không có mốc thì reset_epoch là 0, nghĩa là chưa biết; không tự đặt mốc.
    check(
        'CANARY: không có mốc reset thì reset_epoch = 0, không bịa',
        hit is not None and hit.reset_epoch == 0.0,
    )
    # Mốc đã qua cũng là chưa biết.
    hit = parse_sub(f'Claude AI usage limit reached|{int(NOW) - 500}', now=NOW)
    check('mốc đã qua thì xem như chưa biết', hit is not None and hit.reset_epoch == 0.0)

    # Các lỗi khác có cách xử lý riêng, không được nhầm thành hết lượt thuê bao.
    other_errors = (
        '',
        None,
        'Không tìm thấy Codex CLI',
        'invalid api key',
        'on tokens per minute (TPM): Limit 12000, Used 8812, Requested 4701',
    )
    for text in other_errors:
        check(f'{str(text)[:38]!r} không bị nhầm là hết lượt thuê bao', parse_sub(text) is None)
    # Chiều ngược lại: hết lượt thuê bao không được đi vào đường thu nhỏ prompt.
    check(
        'CANARY: hết lượt thuê bao không bị hiểu là hạn mức token',
        limit_learner.parse_limit_error(429, f'Claude AI usage limit reached|{int(NOW) + 60}')
        is None,
    )


def check_user_message():
    """Phần 7: câu báo cho người dùng và chỗ main.py dùng nó."""
    hit = parse_sub(f'Claude AI usage limit reached|{int(time.time()) + 5400}')
    message = model_limits.subscription_blocked_hint(hit, ('Groq (API)',))
    check('câu báo nói rõ gói Claude đã hết lượt', 'Claude' in message)
    check('câu báo nói còn bao lâu', 'giờ' in message or 'phút' in message)
    check('câu báo chỉ bộ não đang sẵn để dùng tạm', 'Groq (API)' in message)
    # Hạn mức thuê bao tính lượt theo giờ; rút gọn câu hỏi không giải quyết được, khuyên vậy là
    # chỉ sai hướng.
    check(
        'CANARY: không khuyên rút gọn yêu cầu (không giúp với hạn mức theo giờ)',
        'KHÔNG giúp' in message,
    )
    check('câu báo không có dấu gạch dài', '\u2014' not in message)

    codex_hit = parse_sub("You've hit your usage limit.", engine_hint='codex')
    codex_message = model_limits.subscription_blocked_hint(codex_hit, ())
    check('không biết mốc reset thì nói thẳng là chưa biết', 'chưa biết' in codex_message)
    check('chưa có bộ não dự phòng thì gợi ý thêm ở trang Models', 'Models' in codex_message)

    # Bốn nhánh CLI cùng đi qua `_limit_frame` (khung lỗi kèm mốc reset để hẹn chạy lại);
    # `_subscription_limit_message` vẫn dùng cho Telegram.
    check(
        'main.py có hàm đổi lỗi thô thành câu dễ hiểu',
        'def _subscription_limit_message(' in MAIN_SOURCE
        and 'def _subscription_limit_event(' in MAIN_SOURCE,
    )
    check(
        'cửa chung của bốn nhánh dùng hàm đó',
        'notice, lim = _subscription_limit_event(raw or "", engine_hint)' in MAIN_SOURCE,
    )
    # Nhánh Claude Code đọc sự kiện trong `_consume_claude` nên thụt sâu thêm một nấc như Codex.
    # Antigravity CLI (gói Google) và Grok Build CLI (gói SuperGrok / X Premium+) theo cùng luật.
    check(
        'CANARY: nhánh Claude Code báo bằng câu đã đổi',
        't.limit_frame(event.get("content") or "", "claude-code"' in MAIN_SOURCE,
    )
    check(
        'CANARY: nhánh Codex báo bằng câu đã đổi',
        't.limit_frame(ev.get("content") or "", "codex"' in MAIN_SOURCE,
    )
    check(
        'CANARY: nhánh Antigravity CLI báo bằng câu đã đổi',
        't.limit_frame(ev.get("content") or "", "antigravity-cli"' in MAIN_SOURCE,
    )
    check(
        'CANARY: nhánh Grok Build CLI báo bằng câu đã đổi',
        't.limit_frame(ev.get("content") or "", "grok-cli"' in MAIN_SOURCE,
    )
    check(
        'không nhận ra thì vẫn trả nguyên lỗi gốc, không làm mất',
        '"content": notice or raw or ""' in MAIN_SOURCE,
    )
    check(
        'hàm đổi câu tự nuốt lỗi của nó, không làm hỏng câu báo',
        main._subscription_limit_message(None, 'claude-code') == ''
        and main._subscription_limit_message(12345, 'codex') == '',
    )
    # Không tự đổi engine thay người dùng: đổi là tiêu hạn mức của tài khoản khác, có khi tốn
    # tiền thật. Naota chỉ báo rõ để người dùng quyết.
    message_func = MAIN_SOURCE.split('def _subscription_limit_message(')[1][:1400]
    check('CANARY: không tự đổi bộ não thay người dùng', '_set_main_model' not in message_func)


def check_saving_preset_table():
    """Phần 8 (bảng): mức Tiết kiệm ghi hạn mức vào chỗ Phase 8 đọc."""
    check('main có bảng chỗ đọc hạn mức của từng đường', hasattr(main, 'QUOTA_OWNER_OF'))
    for path in ('conversation_state_canary', 'memory_canary', 'lazy_skill_canary'):
        check(
            f"'{path}' lấy hạn mức từ context_sources",
            main.QUOTA_OWNER_OF.get(path) == 'context_sources',
        )


async def check_saving_preset_live():
    """Phần 8 (chạy thật): bấm mức Tiết kiệm với engine API rồi với Claude Code."""
    settings = cfg.read_settings()
    settings.setdefault('model', {})['main'] = {
        'provider': 'groq',
        'model': 'llama-3.3-70b-versatile',
    }
    settings['model']['groq_api_key'] = 'gsk_test'
    cfg.write_settings(settings)

    result = await main.runtime_preset_set(level='saving')
    check('bấm mức Tiết kiệm trả ok', isinstance(result, dict) and result.get('ok'))
    runtime = cfg.read_settings()['context_runtime']
    # Lỗi cũ: ba đường bật, mode sang canary, nhưng chỗ chúng đọc hạn mức vẫn trống nên lượt nào
    # cũng về legacy.
    profiles = (runtime.get('context_sources') or {}).get('quota_profiles') or []
    check('CANARY: hạn mức nằm trong context_sources, chỗ Phase 8 đọc', len(profiles) > 0)
    groq_quota = acr.AdaptiveContextCanary._quota(
        {'context_runtime': runtime}, 'groq', 'llama-3.3-70b-versatile'
    )
    check('Phase 8 dựng ngân sách được từ hạn mức đó', groq_quota is not None)

    # Gói thuê bao không có hạn mức token để ghi, và không được cảnh báo vô cớ: Phase 8 dùng
    # trần ngữ cảnh, không cần quota profile.
    settings = cfg.read_settings()
    settings['model']['main'] = {'provider': 'anthropic-cli', 'model': 'opus'}
    settings['context_runtime']['context_sources']['quota_profiles'] = []
    cfg.write_settings(settings)
    result = await main.runtime_preset_set(level='saving')
    check(
        'với Claude Code, bấm mức Tiết kiệm cũng ok', isinstance(result, dict) and result.get('ok')
    )
    check(
        'CANARY: gói thuê bao không nhận cảnh báo hạn mức vô cớ', not (result.get('canh_bao') or [])
    )
    runtime = cfg.read_settings()['context_runtime']
    check(
        'Phase 8 vẫn có ngân sách từ trần ngữ cảnh thuê bao',
        subscription_quota({'context_runtime': runtime}) is not None,
    )


check_provider_gate()
check_subscription_budget()
check_soft_over_budget()
check_real_path_wiring()
check_skill_mirror()
check_limit_detection()
check_user_message()
check_saving_preset_table()
asyncio.run(check_saving_preset_live())

print()
if failed:
    print(f'THẤT BẠI {len(failed)}: {failed}')
    sys.exit(1)
print('OK - test_subscription_router: tất cả pass')
