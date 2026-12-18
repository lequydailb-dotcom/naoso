"""The token-saving shortcut must never swallow a turn that needs the brain.

    python tests/run.py duong_tat_khong_nuot_viec

A real case, measured on a real brain. The "Siêu tiết kiệm" level is the factory default, i.e.
`canary.allocation_basis_points = 10000`, so EVERY chat turn passes this gate. The shortcut
deliberately sends no tools, reads no memory and no conversation history, so each turn it wrongly
takes is a turn Naota answers as if it had no brain at all.

Three turns of one conversation, three different failures, one root cause:

    "viết bài ... dùng dữ liệu dự án DUANMAU ... dùng workflow viết bài chuyên sâu"
        -> ALLOW matched "là gì" inside the article TITLE -> shortcut -> Naota replied that it had
           no DUANMAU project data and no tools, and asked the user to paste the documents in.

    "uh, vậy viết bài đi"
        -> ALLOW matched "viết" -> shortcut -> no history -> "what topic do you want? I have no
           earlier conversation."

    (a workflow that really is in the registry, called by its exact name)
        -> the resolver hard-filters kinds `workflow`/`skill` out of `ranked`, so their score
           never reached the gate. Naming one of your own workflows still took the shortcut.

The rule settled here: anything pointing at the BRAIN (data, projects, notes), at NAOTA'S OWN
CAPABILITIES (workflow, skill, agent, plugin) or at the PREVIOUS TURN (a follow-up) takes the full
path. Pay in tokens, never in an empty answer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

from capability_registry import CapabilityRegistry
from capability_resolver import ActorPolicy, DeterministicResolver
from context_compiler import ContextCompiler
from context_runtime import ObserveRuntime
from fast_path_runtime import FastIntentClassifier, FastPathCanary

DUANMAU_ARTICLE_REQUEST = (
    'viết cho tôi bài viết chuyên sâu với tiêu đề " Cà Phê Muối Là Gì? Tìm Hiểu Đặc Điểm Và '
    'Giá Trị Của Chiến Kê " sử dụng dữ liệu dự án DUANMAU để viết bài. Sử dụng workflows '
    'viết bài chuyên sâu để hoàn thành bài viết.'
)
HEADLINE_WORKFLOW = [
    {
        'slug': 'dat-tieu-de-hap-dan',
        'name': 'Đặt tiêu đề hấp dẫn',
        'description': 'Đặt tiêu đề hấp dẫn cho bài viết theo khung đã chốt',
    }
]
HEADLINE_REQUEST = 'đặt tiêu đề hấp dẫn cho bài này'

# Prompts by language that must stay on the full path, and ones that may still take the shortcut.
POINTS_AT_BRAIN_OR_CAPABILITY = {
    'vi': (
        DUANMAU_ARTICLE_REQUEST,
        'viết lại đoạn này theo skill salepage',
        'dùng agent biên tập để viết lại giúp anh',
        'viết bài dựa trên dữ liệu bên mình',
        'tóm tắt ghi chú trong bộ não',
        'viết bài theo quy trình sẵn có',
    ),
    'en': (
        'write a deep dive article using the DUANMAU project data',
        'rewrite this with my salepage skill',
        'summarize the notes in my second brain',
    ),
}
FOLLOWS_PREVIOUS_TURN = {
    'vi': (
        'uh, vậy viết bài đi',
        'ok viết đi',
        'thế tóm tắt lại đi',
        'rồi, dịch nốt đoạn còn lại',
        'viết tiếp đi',
    ),
    'en': ('ok, write it then', 'go on, summarize it'),
}
SELF_CONTAINED = {
    'vi': (
        'Giải thích entropy là gì',
        'Viết cho anh 5 tiêu đề về học tập',
        'Dịch câu này sang tiếng Anh: cảm ơn anh',
    ),
    'en': ('Explain what entropy is', 'Draft five headlines about learning'),
}


def canary_settings(allocation=10_000):
    groq_profile = {
        'id': 'groq-test',
        'provider': 'groq',
        'model_pattern': 'llama-*',
        'rolling_tpm': 12_000,
        'max_input_tokens': 8000,
        'reserved_output_tokens': 600,
        'window_seconds': 60,
    }
    canary = {
        'policy_version': 'test-nuot-viec-v1',
        'allocation_basis_points': allocation,
        'salt': 'test-salt-v1',
        'channels': ['dashboard'],
        'provider_kinds': ['api'],
        'registry_max_age_seconds': 900,
        'estimator_safety_factor': 1.35,
        'min_resolver_score': 0.45,
        'quota_profiles': [groq_profile],
    }
    return {'context_runtime': {'mode': 'canary', 'retention_days': 14, 'canary': canary}}


def build_stack(tmp_path, workflows=(), skills=()):
    """Load workflows and skills into the registry BEFORE pinning its revision on the trace.

    Loaded afterwards, `prepare` returns `registry_revision_changed` and the test takes the wrong
    branch: green for some other reason, not because the gate did its job.
    """
    settings = canary_settings()

    def read_settings():
        return settings

    brain = tmp_path / 'brain'
    registry = CapabilityRegistry(tmp_path / 'registry')
    registry.refresh_tools(brain, [], {})
    if workflows:
        registry.refresh_workflows(brain, workflows)
    if skills:
        registry.refresh_skills(brain, skills)
    resolver = DeterministicResolver(registry)
    runtime = ObserveRuntime(tmp_path / 'runtime', settings_reader=read_settings)
    trace = runtime.start_turn('session-nuot-viec', str(brain), 'dashboard')
    trace.registry_revision = registry.revision(brain)
    canary = FastPathCanary(
        registry, resolver, ContextCompiler(registry), runtime, settings_reader=read_settings
    )
    return brain, resolver, trace, canary


def eligibility(prompts_by_language):
    """Yield (prompt, eligible?) for every prompt, classified in its own language."""
    classifier = FastIntentClassifier()
    for language, prompts in prompts_by_language.items():
        for prompt in prompts:
            yield prompt, classifier.classify(prompt, lang=language).eligible


def test_brain_or_capability_requests_skip_the_shortcut():
    for prompt, eligible in eligibility(POINTS_AT_BRAIN_OR_CAPABILITY):
        assert not eligible, prompt


def test_follow_up_turns_skip_the_shortcut():
    for prompt, eligible in eligibility(FOLLOWS_PREVIOUS_TURN):
        assert not eligible, prompt


def test_self_contained_requests_still_take_the_shortcut():
    # Guard against tightening too far: genuinely standalone asks keep saving tokens.
    for prompt, eligible in eligibility(SELF_CONTAINED):
        assert eligible, prompt


def test_resolver_reports_score_of_hard_filtered_kinds(tmp_path):
    """`ranked` holds no workflow or skill, so the gate must find the blocked score elsewhere."""
    brain, resolver, _, _ = build_stack(tmp_path, workflows=HEADLINE_WORKFLOW)
    resolution = resolver.resolve(
        HEADLINE_REQUEST, str(brain), ActorPolicy(mode='full', channel='dashboard')
    )
    assert resolution['selected_count'] == 0
    assert resolution['filtered'].get('capability_kind'), 'workflow phải bị hard-filter như cũ'
    blocked = resolution.get('blocked_best') or {}
    assert blocked.get('capability_kind', 0) >= 0.45, blocked


def test_naming_own_workflow_skips_the_shortcut(tmp_path):
    brain, _, trace, canary = build_stack(tmp_path, workflows=HEADLINE_WORKFLOW)
    # The request contains none of the vocabulary gate's keywords. If the vocabulary gate refused
    # it on its own, this test would no longer be testing the resolver layer.
    assert FastIntentClassifier().classify(HEADLINE_REQUEST, lang='vi').eligible
    plan = canary.prepare(
        trace,
        HEADLINE_REQUEST,
        str(brain),
        'dashboard',
        'groq',
        'llama-3.3',
        'api',
        lang='vi',
        lang_tra_loi='vi',
    )
    assert plan.action == 'legacy', (plan.action, plan.reason)
    assert plan.reason == 'capability_kind_blocked', plan.reason


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
