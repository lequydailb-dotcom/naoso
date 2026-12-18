"""Why the "Siêu tiết kiệm" level never ran once on machines with many MCPs connected.

    python tests/run.py duong_tat_bi_chan

What was seen: the chat never showed the word Tức thì, and some turns showed no label at all.
Two symptoms, two separate bugs, and neither one shows up on a dev machine.

1. THE SHORTCUT WAS BLOCKED ON EVERY TURN. The admission door checked `candidate_count > 0`, the
   number of candidates found by TEXT matching, counted BEFORE scoring and BEFORE permission
   filtering. With a few hundred MCP tools attached (Gmail, Drive, Calendar, ads...) nearly every
   Vietnamese sentence hits some tool through a common word, so the condition held on every turn
   and the shortcut never ran. The more sources connected, the less was saved: the opposite of
   the promise. A dev machine has an almost empty tool list, so every test stayed green while
   the real machine sat still.

2. SEVERAL REPLY BRANCHES CARRIED NO LABEL. The "mode + tokens" line under an answer travels in
   the `response` packet, and only some branches attached it. The gateway branch (reminders),
   the lookup branch, the over-quota refusal... all sent a bare answer, which is exactly what the
   user described: some turns labelled, some with nothing.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-duongtat-')

import config as cfg  # noqa: E402
import fast_path_runtime as fp  # noqa: E402

_failures = []


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


# Minimal stand-ins for the canary's collaborators: just enough surface for `prepare`.


class RecordingRuntime:
    def __init__(self):
        self.events = []

    def pin_execution_path(self, trace, path, bucket, ver, reason):
        return path

    def record_runtime_event(self, trace, ten, data):
        self.events.append((ten, data))

    def admit_quota(self, *a, **k):
        class Admitted:
            allowed = True
            reason = ''
            reservation_id = 'r1'

        return Admitted()


class FreshRegistry:
    def inventory_status(self, brain):
        return {'ready': True, 'age_seconds': 1.0, 'revision': 'reg_x'}


class CrowdedResolver:
    """Behaves like a REAL machine: hundreds of tools, so every sentence finds candidates, yet
    none truly matches. `ranked` is the scored list."""

    def __init__(self, top_score, candidate_count=180):
        self.top_score = top_score
        self.candidate_count = candidate_count

    def resolve(self, objective, brain, actor):
        return {
            'policy_version': 'p',
            'registry_revision': 'reg_x',
            'candidate_count': self.candidate_count,
            'selected_count': 0,
            'ranked': [{'capability_id': 'c1', 'name': 'x', 'score': self.top_score}],
            'filtered': {'required_mode': 12},
            'miss_class': 'coverage',
        }


class FastCapsule:
    capsule_hash = 'h'
    rendered_request = {'messages': [{'role': 'system', 'content': 'x'}]}
    path = 'fast'


class CompiledFast:
    status = 'compiled'
    capsule = FastCapsule()
    trace_report = {
        'status': 'compiled',
        'path': 'fast',
        'estimated_input_tokens': 100,
        'max_input_tokens': 10000,
        'reserved_output_tokens': 1000,
        'preflight_decision': 'would_allow',
    }


class AlwaysCompiles:
    def compile_canary(self, request, resolution):
        return CompiledFast()


class DashboardTrace:
    session_id = 's1'
    task_id = 't1'
    step_id = 'st1'
    channel = 'dashboard'
    registry_revision = 'reg_x'


CANARY_ON_FOR_EVERYONE = {
    'context_runtime': {
        'mode': 'canary',
        'subscription_context': {'context_window': 180000, 'reserved_output_tokens': 8000},
        'canary': {
            'allocation_basis_points': 10000,
            'channels': ['dashboard'],
            'provider_kinds': ['api', 'oauth', 'cli'],
        },
    }
}


def prepare_turn(top_score, candidate_count=180):
    """Run one admission decision; return the plan and the runtime that logged its events."""
    runtime = RecordingRuntime()
    canary = fp.FastPathCanary(
        runtime=runtime,
        registry=FreshRegistry(),
        resolver=CrowdedResolver(top_score, candidate_count),
        compiler=AlwaysCompiles(),
        settings_reader=lambda: CANARY_ON_FOR_EVERYONE,
    )
    plan = canary.prepare(
        DashboardTrace(),
        'giờ Việt Nam là mấy giờ',
        'brain-a',
        'dashboard',
        'anthropic',
        'claude',
        'cli',
    )
    return plan, runtime


def check_admission_uses_score():
    """Part 1: the door judges the match SCORE, not how many tools the text happened to hit."""
    policy = fp.CanaryPolicy.from_settings(cfg.read_settings())
    threshold = policy.min_resolver_score
    expect('có ngưỡng điểm khớp', 0.0 < threshold <= 1.0)
    # It must sit in settings.json so an operator can tune it. The code has a fallback, so a
    # missing key still behaves correctly; nobody would just find the knob to turn.
    default_canary = (cfg._DEFAULT['context_runtime'] or {}).get('canary') or {}
    expect(
        'ngưỡng có mặt trong cấu hình mặc định để chỉnh được',
        'min_resolver_score' in default_canary,
    )
    custom = fp.CanaryPolicy.from_settings(
        {'context_runtime': {'canary': {'min_resolver_score': 0.9}}}
    )
    expect('ngưỡng đọc được từ cấu hình', custom.min_resolver_score == 0.9)

    # The real server case: 180 tools found, none actually matching.
    plan, _ = prepare_turn(top_score=0.05)
    expect('CANARY: dò trúng nhiều nhưng điểm thấp thì VẪN đi đường tắt', plan.action == 'execute')
    expect("và lý do không còn là 'mơ hồ'", plan.reason != 'capability_ambiguous')

    # A near match must still hand over to the full path: the filter may not become useless.
    plan, _ = prepare_turn(top_score=0.9)
    expect(
        'có capability suýt khớp thì nhường đường thường',
        plan.action == 'legacy' and plan.reason == 'capability_ambiguous',
    )
    # Exactly at the threshold counts as a match (>=).
    plan, _ = prepare_turn(top_score=threshold)
    expect('đúng ngay ngưỡng thì chặn', plan.reason == 'capability_ambiguous')
    plan, _ = prepare_turn(top_score=0.0, candidate_count=0)
    expect('kho tool rỗng thì đi tắt như cũ', plan.action == 'execute')

    # The score must be logged, or the next investigation is guesswork again.
    plan, runtime = prepare_turn(top_score=0.05)
    resolver_event = dict(runtime.events).get('resolver.canary') or {}
    expect('có ghi lại điểm cao nhất để chẩn đoán', 'top_score' in resolver_event)
    expect('và ghi cả ngưỡng đang dùng', 'min_resolver_score' in resolver_event)


def response_packets_without_label(lines, max_span=10):
    """Line numbers of `"type": "response"` packets whose literal lacks a `_ctx_frame` call.

    A packet runs from its "type" line to the closing `}))`; spans longer than `max_span` lines
    are not packet literals and are ignored.
    """
    unlabelled = []
    for start, line in enumerate(lines):
        if '"type": "response"' not in line:
            continue
        end = start
        while end < len(lines) and not lines[end].strip().startswith('}))'):
            end += 1
        if end >= len(lines) or end - start > max_span:
            continue
        if '_ctx_frame' not in '\n'.join(lines[start : end + 1]):
            unlabelled.append(start + 1)
    return unlabelled


def check_every_reply_is_labelled(main_source):
    """Part 2: each reply packet of a chat turn carries the mode label."""
    missing = response_packets_without_label(main_source.split('\n'))
    expect(f'CANARY: mọi gói trả lời đều mang nhãn chế độ (thiếu ở dòng {missing})', not missing)
    # The label is only useful if it can say "shortcut", so its builder must really exist.
    tree = ast.parse(main_source)
    expect(
        'hàm dựng nhãn có thật',
        any(
            isinstance(node, ast.FunctionDef) and node.name == '_ctx_frame'
            for node in ast.walk(tree)
        ),
    )


def check_repeated_reasons_are_ranked(main_source):
    """Part 3: the page names the REPEATING reason instead of making the user count."""
    import main

    # The most frequent reason deliberately sorts LAST alphabetically: ranking by name instead of
    # by count would show up at once, whereas data already in order looks right either way.
    turns = [
        {'execution_path': 'sources', 'ly_do': 'registry_stale'},
        {'execution_path': 'sources', 'ly_do': 'registry_stale'},
        {'execution_path': 'legacy', 'ly_do': 'capability_ambiguous'},
        {'execution_path': 'fast', 'ly_do': 'admitted'},
        {'execution_path': 'sources', 'ly_do': ''},
    ]
    summary = main._vi_sao_chua_di_tat(turns)
    expect('đếm đúng số lượt không đi tắt', summary['tong'] == 3)
    expect(
        'xếp lý do nhiều nhất lên đầu',
        summary['top']
        and summary['top'][0]['ma'] == 'registry_stale'
        and summary['top'][0]['so_lan'] == 2,
    )
    expect(
        'lượt đã đi tắt không bị tính là lý do',
        all(reason['ma'] != 'admitted' for reason in summary['top']),
    )

    # The "why no shortcut yet" block moved with the Tiết kiệm page when that page merged into
    # Mức dùng. The ranking is still computed and still served on `/runtime/diagnostics` for
    # operators; no screen is obliged to draw it for end users any more.
    expect(
        'máy chủ vẫn xếp hạng lý do và trả ra',
        '_vi_sao_chua_di_tat(' in main_source and '"vi_sao"' in main_source,
    )
    expect('máy chủ có trả khối đó', '"vi_sao"' in main_source)


main_py = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
check_admission_uses_score()
check_every_reply_is_labelled(main_py)
check_repeated_reasons_are_ranked(main_py)

print()
if _failures:
    print(f'THẤT BẠI {len(_failures)}: {_failures}')
    sys.exit(1)
print('OK - test_duong_tat_bi_chan: tất cả pass')
