"""Resonance M1: một lượt engine chạy qua đường thật của Naota, trả receipt do host tự quan sát.

Có hai phần, báo cáo TÁCH RIÊNG:
  1. Engine giả (luôn chạy, CI chạy): kiểm luồng run_once và bộ chọn engine chỉ chữ.
  2. Pilot thật (chỉ khi đặt NAOTA_RESONANCE_PILOT=1): gọi engine việc nền đang chọn qua
     main._resonance_engine, trên dữ liệu mô phỏng, trong một NAOTA_STATE_DIR tạm.

    python tests/run.py resonance_mvp_integration -v

Pilot thật cần thêm NAOTA_RESONANCE_PILOT_SETTINGS là đường dẫn tới settings.json thật. Test CHỈ đọc các khối
model.auxiliary / model.main / model.engine / model.claude_model trong file đó (không đọc khoá) rồi chép vào
settings.json của thư mục tạm, không ghi gì vào state thật. NAOTA_RESONANCE_PILOT_CALLS (mặc định 1, trần 5) giới hạn
số lượt gọi model.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path

PILOT = os.environ.get('NAOTA_RESONANCE_PILOT') == '1'
_STATE = tempfile.mkdtemp(prefix='naota-resonance-m1-')
os.environ['NAOTA_STATE_DIR'] = _STATE


def copy_engine_choice():
    """Chép đúng các ô CHỌN engine từ settings thật sang state tạm. Không chép khoá: Claude/Codex dùng đăng nhập CLI."""
    source = os.environ.get('NAOTA_RESONANCE_PILOT_SETTINGS', '')
    if not source or not Path(source).is_file():
        print('FAIL pilot: thiếu NAOTA_RESONANCE_PILOT_SETTINGS trỏ tới settings.json thật')
        sys.exit(1)
    live_model = json.loads(Path(source).read_text(encoding='utf-8')).get('model') or {}
    wanted = ('auxiliary', 'main', 'engine', 'claude_model')
    chosen = {field: live_model[field] for field in wanted if field in live_model}
    Path(_STATE, 'settings.json').write_text(
        json.dumps({'model': chosen}, ensure_ascii=False), encoding='utf-8', newline='\n'
    )


if PILOT:
    copy_engine_choice()

import aux_engine  # noqa: E402
import resonance as R  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


# ───────────────────────────── engine giả ─────────────────────────────
class FakeEngine:
    """Engine giả: chờ `delay` giây rồi phát lần lượt `events`; đếm số lần bị gọi."""

    def __init__(self, events, available=True, delay=0.0):
        self.events = events
        self.available = available
        self.delay = delay
        self.queries = 0
        self.max_wall_s = None

    def is_available(self):
        return self.available

    async def query(self, prompt):
        self.queries += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        for event in self.events:
            yield event


def make_deps(engine, calls=5, info=None, **kw):
    """GoalDeps dựng `engine`; trả thêm bộ đếm số lần hàm dựng được gọi."""
    built = {'n': 0}

    def factory(system_prompt, tag):
        built['n'] += 1
        return engine, dict(info or {'provider': 'fake', 'model': 'fake-1'})

    return R.GoalDeps(engine_factory=factory, budget=R.CallBudget(calls), **kw), built


def out_dir():
    return Path(tempfile.mkdtemp(prefix='res-out-'))


def goal_in(folder):
    return R.GoalRecord(
        id='g_test', brain_id='b1', owner='naota', revision=3, output_root=str(folder)
    )


def run(deps, goal, action_id, prompt='Viết ba gạch đầu dòng.'):
    return asyncio.run(deps.run_once(goal, prompt, action_id))


def final(content, **extra):
    return {'type': 'final', 'content': content, **extra}


def is_empty(folder):
    return not any(folder.iterdir())


def check_success_and_replay():
    """Thành công: host tự ghi, tự băm; usage lấy từ final của Claude SDK. Chạy lại cùng action_id thì không gọi nữa."""
    folder = out_dir()
    engine = FakeEngine(
        [final('- một\n- hai\n- ba', tokens_in=120, tokens_out=30, cost_usd=0.0, duration_ms=900)]
    )
    deps, _built = make_deps(engine)
    receipt = run(deps, goal_in(folder), 'act_001')
    output = folder / 'act_001.md'
    check('thành công: status succeeded', receipt.status == 'succeeded')
    check(
        'thành công: host đã ghi file đầu ra',
        output.is_file() and output.read_text(encoding='utf-8').startswith('- một'),
    )
    check(
        'thành công: sha256 khớp đúng byte trên đĩa',
        receipt.output_sha256 == hashlib.sha256(output.read_bytes()).hexdigest(),
    )
    check('thành công: file LF, không CRLF', b'\r' not in output.read_bytes())
    usage = receipt.usage
    check(
        'thành công: usage lấy từ final',
        usage and usage['tokens_in'] == 120 and usage['tokens_out'] == 30,
    )
    check(
        'thành công: ghim goal và revision', receipt.goal_id == 'g_test' and receipt.revision == 3
    )
    check('thành công: ghi engine thật sự chạy', receipt.engine.get('provider') == 'fake')
    check('thành công: đã giữ chỗ đúng 1 lượt', deps.budget.used == 1)
    check('thành công: đặt trần wall-clock lên engine', engine.max_wall_s == deps.max_wall_s)
    check('thành công: receipt ra dict được', json.dumps(receipt.to_dict(), ensure_ascii=False))

    again = run(deps, goal_in(folder), 'act_001')
    check(
        'lặp action_id: cancelled action_exists',
        again.status == 'cancelled' and again.error_code == 'action_exists',
    )
    check('lặp action_id: model chỉ được gọi một lần', engine.queries == 1)
    check('lặp action_id: không tốn thêm lượt', deps.budget.used == 1)


def check_usage_and_budget():
    # Usage không đo được thì là None, không phải 0.
    deps, _ = make_deps(FakeEngine([final('xong')]))
    receipt = run(deps, goal_in(out_dir()), 'act_003')
    check(
        'usage không có: None chứ không phải 0',
        receipt.status == 'succeeded' and receipt.usage is None,
    )

    # Usage đến từ sự kiện của engine API.
    usage_event = {'type': 'usage', 'input': 50, 'output': 7, 'cost': 0.0001}
    deps, _ = make_deps(FakeEngine([usage_event, final('xong')]))
    usage = run(deps, goal_in(Path(tempfile.mkdtemp())), 'act_004').usage
    check(
        'usage engine API: cộng đúng',
        usage and usage['tokens_in'] == 50 and usage['cost_usd'] == 0.0001,
    )

    # Hết hạn mức: không dựng engine, không gọi model.
    engine = FakeEngine([final('x')])
    deps, built = make_deps(engine, calls=0)
    receipt = run(deps, goal_in(Path(tempfile.mkdtemp())), 'act_005')
    check(
        'hết lượt: cancelled budget_exhausted',
        receipt.status == 'cancelled' and receipt.error_code == 'budget_exhausted',
    )
    check('hết lượt: không dựng engine, không gọi model', built['n'] == 0 and engine.queries == 0)


def fail_case(name, events, code, called=True, **engine_kw):
    folder = out_dir()
    deps, _ = make_deps(FakeEngine(events, **engine_kw))
    receipt = run(deps, goal_in(folder), 'act_fail')
    check(f'{name}: failed {code}', receipt.status == 'failed' and receipt.error_code == code)
    check(f'{name}: không có file đầu ra', is_empty(folder))
    # Giữ chỗ trước, đối soát sau: model đã được gọi thì tính một lượt, chưa gọi thì trả chỗ lại.
    budget_note = 'tính 1 lượt' if called else 'được trả lại'
    check(f'{name}: hạn mức {budget_note}', deps.budget.used == (1 if called else 0))
    return receipt


def check_failures():
    fail_case('engine báo lỗi', [{'type': 'error', 'content': 'hết lượt gói'}], 'engine_error')
    fail_case(
        'engine mất đăng nhập trả final',
        [final('Not logged in · Please run /login')],
        'engine_auth',
    )
    fail_case('đua làm mới token', [final('x', dua_token=True)], 'engine_session_race')
    receipt = fail_case(
        'gọi công cụ trong lượt chỉ chữ',
        [{'type': 'tool_call', 'name': 'Write', 'input': {}}, final('đã ghi')],
        'tool_call_in_text_only',
    )
    check('gọi công cụ: đếm được số lần', receipt.tool_calls_observed == 1)
    fail_case('trả rỗng', [final('   ')], 'empty_output')
    fail_case('không có final', [{'type': 'usage', 'input': 1, 'output': 0}], 'empty_output')
    fail_case(
        'engine chưa sẵn sàng',
        [final('x')],
        'engine_unavailable',
        called=False,
        available=False,
    )


def explode(system_prompt, tag):
    raise RuntimeError('không dựng được')


def check_factory_problems():
    # Factory báo blocked thì không chạy gì và không mất lượt.
    deps = R.GoalDeps(
        engine_factory=lambda s, t: (None, {'blocked': 'antigravity không tắt được công cụ'}),
        budget=R.CallBudget(2),
    )
    receipt = run(deps, goal_in(Path(tempfile.mkdtemp())), 'act_blk')
    check(
        'factory blocked: failed engine_blocked kèm lý do',
        receipt.status == 'failed'
        and receipt.error_code == 'engine_blocked'
        and 'antigravity' in receipt.error_detail,
    )
    check('factory blocked: trả lại chỗ đã giữ', deps.budget.used == 0)

    deps = R.GoalDeps(engine_factory=explode, budget=R.CallBudget(2))
    receipt = run(deps, goal_in(Path(tempfile.mkdtemp())), 'act_boom')
    check(
        'factory ném lỗi: failed engine_build, trả lại chỗ',
        receipt.error_code == 'engine_build' and deps.budget.used == 0,
    )

    # Quá trần thời gian.
    folder = Path(tempfile.mkdtemp())
    deps, _ = make_deps(FakeEngine([final('muộn')], delay=0.5), max_wall_s=0, wall_grace_s=0.05)
    receipt = run(deps, goal_in(folder), 'act_slow')
    check(
        'quá giờ: failed timeout, không ghi',
        receipt.status == 'failed' and receipt.error_code == 'timeout' and is_empty(folder),
    )

    # Vùng ghi và action_id.
    deps, built = make_deps(FakeEngine([final('x')]))
    outside = R.GoalRecord('g', 'b', 'naota', 1, str(Path(_STATE) / 'khong-ton-tai'))
    receipt = run(deps, outside, 'act_scope')
    check(
        'vùng ghi chưa cấp: cancelled output_scope',
        receipt.status == 'cancelled' and receipt.error_code == 'output_scope',
    )
    receipt = run(deps, goal_in(Path(tempfile.mkdtemp())), '../../thoat')
    check(
        'action_id lạ: cancelled invalid_action_id',
        receipt.status == 'cancelled' and receipt.error_code == 'invalid_action_id',
    )
    check('vùng ghi / id sai: không dựng engine', built['n'] == 0)


check_success_and_replay()
check_usage_and_budget()
check_failures()
check_factory_problems()


# ─────────────── bộ chọn engine chỉ chữ, chạy trên aux_engine thật ───────────────
def fake_cli(allowed_tools=('naota_reply_policy_khong_cong_cu',)):
    # Giống engine Claude của _reply_policy_sandbox_engine: allowed_tools có giá trị thì cổng can_use_tool từ chối mọi
    # công cụ, và đó là cơ chế chỉ chữ duy nhất bộ chọn tin cho mắt Claude. cwd là thư mục tạm, như một thư mục trống
    # thật: strip_tools của Grok ghi .grok/config.toml vào cwd, còn cwd None thì nó ghi vào thư mục đang đứng (gốc
    # repo) và làm test_ignore_files đỏ.
    return types.SimpleNamespace(
        system_prompt='s',
        naota_vault=None,
        naota_mode='suggest',
        tag='resonance',
        model=None,
        cwd=tempfile.mkdtemp(prefix='res-cwd-'),
        allowed_tools=list(allowed_tools) if allowed_tools else None,
    )


CLAUDE = {'provider': 'anthropic-cli', 'model': 'sonnet'}


def stripped_swap(base, spec, settings=None):
    """Đi đúng đường thật: aux_engine.swap rồi strip_tools trên cùng engine gốc."""
    if settings is None:
        settings = {'model': {'auxiliary': spec}}
    swapped = aux_engine.swap(base, mode='suggest', tag='resonance', spec=spec, settings=settings)
    return aux_engine.strip_tools(swapped, base)


def pick(engine, base, spec):
    return R.pick_text_only_link(engine, base, spec, aux_engine._FallbackChain)


def first_link(engine):
    return engine._all()[0] if isinstance(engine, aux_engine._FallbackChain) else engine


def check_claude_and_api_links():
    # Claude được chọn, máy có key OpenRouter: swap dựng chuỗi [Claude, OpenRouter free]. Phải giữ đúng Claude.
    base = fake_cli()
    with_openrouter = {
        'model': {
            'auxiliary': CLAUDE,
            'main': {'provider': 'anthropic-cli', 'model': 'opus'},
            'openrouter_key': 'sk-or-gia',
        }
    }
    chain = stripped_swap(base, CLAUDE, with_openrouter)
    check(
        'swap thật dựng chuỗi dự phòng khi có key OpenRouter',
        isinstance(chain, aux_engine._FallbackChain),
    )
    engine, info = pick(chain, base, CLAUDE)
    check(
        'chọn: giữ đúng Claude, bỏ mắt dự phòng',
        engine is base
        and info['provider'] == 'anthropic-cli'
        and info['fallback_links_dropped'] >= 1,
    )
    check('chọn: ghi model đã chọn', info['model'] == 'sonnet')

    # Không có mắt dự phòng: swap trả nguyên engine.
    base = fake_cli()
    engine, info = pick(stripped_swap(base, CLAUDE), base, CLAUDE)
    check(
        'chọn: không chuỗi thì giữ nguyên Claude',
        engine is base and info['fallback_links_dropped'] == 0,
    )

    # Chọn Antigravity: strip_tools không tắt được công cụ của agy nên lùi về Claude. Phải chặn, không chạy thay.
    base = fake_cli()
    antigravity = {'provider': 'antigravity-cli', 'model': ''}
    engine, info = pick(stripped_swap(base, antigravity), base, antigravity)
    check(
        'chọn: Antigravity bị lùi về Claude thì chặn',
        engine is None and 'không tự đổi provider' in info.get('blocked', ''),
    )

    # Chọn OpenRouter có key: mắt đầu là engine API đã tắt công cụ.
    base = fake_cli()
    openrouter = {'provider': 'openrouter', 'model': 'x/y'}
    settings = {'model': {'auxiliary': openrouter, 'openrouter_key': 'sk-or-gia'}}
    engine, info = pick(stripped_swap(base, openrouter, settings), base, openrouter)
    check(
        'chọn: OpenRouter giữ mắt API, không lùi về Claude',
        engine is not None
        and engine is not base
        and info['provider'] == 'openrouter'
        and getattr(engine, 'no_tools', False) is True,
    )

    # Mắt Claude mà KHÔNG có allowed_tools thì không gì chặn công cụ: không được khai là chỉ chữ.
    open_claude = fake_cli(allowed_tools=None)
    engine, info = R.pick_text_only_link(open_claude, open_claude, CLAUDE)
    check(
        'chọn: Claude không có cổng chặn công cụ thì chặn',
        engine is None and 'chỉ chữ' in info.get('blocked', ''),
    )


check_claude_and_api_links()

CODEX = {'provider': 'openai-oauth', 'model': 'gpt-5'}
GROK = {'provider': 'grok-cli', 'model': ''}


def check_codex(sandbox_env):
    import claude_cli

    os.environ['NAOTA_CODEX_SANDBOX'] = sandbox_env
    base = fake_cli()
    swapped = stripped_swap(base, CODEX)
    codex = first_link(swapped)
    check(
        f'Codex thật (sandbox={sandbox_env}): builder dựng đúng CodexCLI',
        isinstance(codex, claude_cli.CodexCLI),
    )
    # strip_tools giờ đưa Codex về chế độ chỉ chữ (tắt công cụ native, không MCP, sandbox chỉ đọc kể cả khi
    # NAOTA_CODEX_SANDBOX=off), nên lượt mục tiêu Auto chạy được trên gói ChatGPT thay vì bị chặn.
    check(
        f'Codex thật (sandbox={sandbox_env}): strip_tools ép sandbox chỉ đọc',
        codex.sandbox == 'read-only',
    )
    engine, info = pick(swapped, base, CODEX)
    check(
        f'chọn: Codex (sandbox={sandbox_env}) chỉ chữ được nhận, giữ đúng provider',
        engine is codex
        and info.get('text_only') is True
        and info.get('provider') == 'openai-oauth',
    )
    # Codex dựng KHÔNG qua strip_tools vẫn còn công cụ native: phải bị từ chối trước mọi lần gọi.
    raw = aux_engine.swap(
        fake_cli(),
        mode='suggest',
        tag='resonance',
        spec=CODEX,
        settings={'model': {'auxiliary': CODEX}},
    )
    if sandbox_env == 'off':
        check(
            'Codex thật (sandbox=off): builder để sandbox None trước strip_tools',
            first_link(raw).sandbox is None,
        )
    engine, info = R.pick_text_only_link(raw, None, CODEX, aux_engine._FallbackChain)
    check(
        f'chọn: Codex chưa qua strip_tools (sandbox={sandbox_env}) vẫn bị chặn',
        engine is None and 'công cụ native' in info.get('blocked', ''),
    )


def check_grok():
    import grok_cli

    base = fake_cli()
    swapped = stripped_swap(base, GROK)
    check('Grok thật: builder dựng đúng GrokCLI', isinstance(first_link(swapped), grok_cli.GrokCLI))
    engine, info = pick(swapped, base, GROK)
    check(
        'chọn: Grok bị chặn trước khi gọi vì còn công cụ native',
        engine is None and 'công cụ native' in info.get('blocked', ''),
    )
    # Engine bị chặn thì run_once không gọi gì và trả lại chỗ đã giữ.
    deps = R.GoalDeps(engine_factory=lambda s, t: pick(swapped, base, GROK), budget=R.CallBudget(1))
    receipt = run(deps, goal_in(Path(tempfile.mkdtemp())), 'act_grok')
    check(
        'run_once với Grok: failed engine_blocked, không tốn lượt',
        receipt.error_code == 'engine_blocked' and deps.budget.used == 0,
    )


def check_native_tool_engines():
    """Review P1-2: Codex và Grok còn công cụ NATIVE (strip_tools chỉ gỡ MCP). Dựng bằng builder THẬT qua aux_engine.swap;
    chỉ giả availability để không cần CLI trên máy, KHÔNG chạy CLI."""
    real_availability = aux_engine.availability
    aux_engine.availability = lambda spec, settings=None: (True, '')
    try:
        for sandbox_env in ('auto', 'off'):
            check_codex(sandbox_env)
        os.environ.pop('NAOTA_CODEX_SANDBOX', None)
        check_grok()
    finally:
        aux_engine.availability = real_availability
        os.environ.pop('NAOTA_CODEX_SANDBOX', None)


check_native_tool_engines()


# ─────────── Review P1-1: Claude kết thúc LỖI nhưng vẫn có chữ (đi qua mapper SDK thật) ───────────
def sdk_result(is_error, subtype, result, usage=None, cost=0.01):
    import claude_sdk_engine
    from claude_agent_sdk import ResultMessage

    message = ResultMessage(
        subtype=subtype,
        duration_ms=1200,
        duration_api_ms=900,
        is_error=is_error,
        num_turns=1,
        session_id='s_m1',
        total_cost_usd=cost,
        usage=usage or {'input_tokens': 100, 'output_tokens': 5},
        result=result,
    )
    events, _sid = claude_sdk_engine.map_message(message)
    return events


def check_sdk_mapper():
    folder = out_dir()
    limit_hit = "You've hit your limit; try again after the reset."
    deps, _ = make_deps(FakeEngine(sdk_result(True, 'error_during_execution', limit_hit)))
    receipt = run(deps, goal_in(folder), 'act_sdkerr')
    check(
        'SDK lỗi có chữ: failed engine_result_error',
        receipt.status == 'failed' and receipt.error_code == 'engine_result_error',
    )
    check('SDK lỗi có chữ: không ghi file đầu ra', is_empty(folder))
    check(
        'SDK lỗi có chữ: vẫn giữ usage của lượt lỗi',
        receipt.usage and receipt.usage.get('tokens_in') == 100,
    )
    check('SDK lỗi có chữ: model đã gọi nên tính 1 lượt', deps.budget.used == 1)

    folder = out_dir()
    deps, _ = make_deps(FakeEngine(sdk_result(False, 'success', '# Việc đang dở\n- một')))
    receipt = run(deps, goal_in(folder), 'act_sdkok')
    check(
        'SDK thành công qua mapper thật: succeeded',
        receipt.status == 'succeeded' and (folder / 'act_sdkok.md').is_file(),
    )
    check(
        'SDK thành công: usage đúng từ mapper thật',
        receipt.usage and receipt.usage['tokens_in'] == 100 and receipt.usage['tokens_out'] == 5,
    )


def check_usage_normalising():
    """Review P2-1: chuẩn hoá usage, thiếu số nào thì để thiếu số đó."""
    import grok_cli

    grok_usage = R._usage_from(
        grok_cli.GrokCLI._usage({'input_tokens': 9028, 'output_tokens': 54}), None
    )
    check(
        'usage Grok thật (input_tokens/output_tokens): đọc đúng',
        grok_usage and grok_usage['tokens_in'] == 9028 and grok_usage['tokens_out'] == 54,
    )
    check(
        'final chỉ có cost: không bịa token bằng 0',
        R._usage_from(final('x', cost_usd=0.02), None) == {'cost_usd': 0.02},
    )
    check('final không có số liệu: usage vẫn None', R._usage_from(final('x'), None) is None)


def check_oversized_output():
    """Review P2-2: đầu ra quá dài không bị cắt âm thầm."""
    folder = out_dir()
    huge = 'x' * R.OUTPUT_MAX_CHARS + 'IMPORTANT_TAIL'
    deps, _ = make_deps(FakeEngine([final(huge, tokens_in=10, tokens_out=9)]))
    receipt = run(deps, goal_in(folder), 'act_big')
    check(
        'đầu ra quá dài: failed output_too_large',
        receipt.status == 'failed' and receipt.error_code == 'output_too_large',
    )
    check('đầu ra quá dài: không công bố file bị cắt', is_empty(folder))
    check('đầu ra quá dài: vẫn giữ usage', receipt.usage and receipt.usage['tokens_out'] == 9)


check_sdk_mapper()
check_usage_normalising()
check_oversized_output()


# ───────────────────────────── pilot thật ─────────────────────────────
PILOT_PROMPT = (
    'Dữ liệu mô phỏng, không phải việc thật. Danh sách việc đang dở: (1) viết ghi chú họp thứ Hai, '
    '(2) gom hoá đơn tháng 9, (3) trả lời email của nhà cung cấp A. Hãy viết một ghi chú Markdown '
    "có tiêu đề '# Việc đang dở' và đúng ba gạch đầu dòng, mỗi gạch một việc, kèm một bước kế tiếp ngắn."
)


def git_state():
    """(commit HEAD, thư mục server có thay đổi chưa commit không); lỗi thì ('', None)."""
    try:
        head = subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=str(ROOT), capture_output=True, text=True, timeout=10
        ).stdout.strip()
        changed = subprocess.run(
            ['git', 'status', '--porcelain', '--', 'server'],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        return head, bool(changed)
    except Exception:  # noqa: BLE001
        return '', None


def without_path(receipt_dict):
    """Bỏ đường dẫn cá nhân: chỉ giữ tên file đầu ra."""
    cleaned = dict(receipt_dict)
    if cleaned.get('output_ref'):
        cleaned['output_ref'] = Path(cleaned['output_ref']).name
    return cleaned


def run_pilot():
    import main  # nạp SAU khi NAOTA_STATE_DIR tạm đã đặt

    calls = max(1, min(int(os.environ.get('NAOTA_RESONANCE_PILOT_CALLS', '1') or 1), 5))
    goal = R.GoalRecord(
        id='g_pilot',
        brain_id='pilot',
        owner='naota',
        revision=1,
        output_root=str(Path(tempfile.mkdtemp(prefix='res-pilot-'))),
    )
    deps = R.GoalDeps(
        engine_factory=main._resonance_engine, budget=R.CallBudget(calls), max_wall_s=300
    )
    receipt = asyncio.run(deps.run_once(goal, PILOT_PROMPT, 'pilot_m1_001'))
    replay = asyncio.run(deps.run_once(goal, PILOT_PROMPT, 'pilot_m1_001'))
    output = Path(receipt.output_ref) if receipt.output_ref else None
    data = output.read_bytes() if output and output.is_file() else b''
    text = data.decode('utf-8') if data else ''
    disk_sha = hashlib.sha256(data).hexdigest() if data else None
    lines = [line for line in text.splitlines() if line.strip()]
    head, dirty = git_state()
    report = {
        'commit': head,
        'server_dirty': dirty,
        'prompt': PILOT_PROMPT,
        'receipt': without_path(receipt.to_dict()),
        'replay_same_action': without_path(replay.to_dict()),
        'budget': {'max_calls': deps.budget.max_calls, 'used': deps.budget.used},
        'disk_sha256': disk_sha,
        'output': text,
    }
    print('PILOT_REPORT ' + json.dumps(report, ensure_ascii=False))
    report_path = os.environ.get('NAOTA_RESONANCE_PILOT_OUT')
    if report_path:
        Path(report_path).write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n'
        )
    check('pilot: receipt succeeded', receipt.status == 'succeeded')
    check(
        'pilot: chạy đúng provider đã chọn',
        receipt.engine.get('provider') == receipt.engine.get('requested_provider'),
    )
    check(
        'pilot: SHA-256 tính lại từ byte trên đĩa khớp receipt',
        bool(disk_sha) and disk_sha == receipt.output_sha256,
    )
    bullets = sum(1 for line in lines if line.lstrip().startswith('- '))
    check(
        'pilot: đầu ra đúng cấu trúc yêu cầu (tiêu đề + đúng 3 gạch đầu dòng)',
        bool(lines) and lines[0].strip() == '# Việc đang dở' and bullets == 3,
    )
    check('pilot: không gọi công cụ', receipt.tool_calls_observed == 0)
    check(
        'pilot: chạy lại cùng action_id không gọi model',
        replay.error_code == 'action_exists' and deps.budget.used == 1,
    )


if PILOT:
    run_pilot()
else:
    print('pilot thật: bỏ qua (đặt NAOTA_RESONANCE_PILOT=1 để chạy)')

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
