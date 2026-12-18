"""Phase 8 adaptive-context tests: memory index, conversation state, lazy skill source, context
compiler and the three canaries, plus the guard that a small base prompt is not wrapped around the
full Claude prompt. pytest style (needs `pytest`), no network."""

import json
import os
import sys
from pathlib import Path


# This file loads server/ without going through _paths.py, so it sets the suite-wide guard itself:
# no real judge or learning engine may be built before any server module is imported.
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_NO_REAL_REVIEW_ENGINE'] = '1'

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / 'server'
if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

import config
import skill_router
from adaptive_context_runtime import AdaptiveContextCanary
from capability_registry import CapabilityRegistry
from capability_resolver import DeterministicResolver
from context_compiler import CompileRequest, ContextCompiler
from context_runtime import ObserveRuntime
from conversation_state import ConversationStateStore
from lazy_skill_runtime import LazySkillSource
from memory_index import MemoryIndex


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def _settings(*features):
    runtime_flags = {
        'mode': 'canary',
        'context_sources': {
            'quota_profiles': [
                {
                    'id': 'test',
                    'provider': 'groq',
                    'model_pattern': 'llama-*',
                    'rolling_tpm': 12000,
                    'max_input_tokens': 10000,
                    'reserved_output_tokens': 1000,
                }
            ]
        },
    }
    default_cfg = {
        'conversation_state_canary': {'allocation_basis_points': 0},
        'memory_canary': {'allocation_basis_points': 0},
        'lazy_skill_canary': {'allocation_basis_points': 0},
    }
    for flag, val in default_cfg.items():
        runtime_flags[flag] = {
            'policy_version': flag + '-test',
            'salt': flag + '-test',
            'channels': ['dashboard'],
            'provider_kinds': ['api'],
            **val,
        }
    for feature in features:
        runtime_flags[feature]['allocation_basis_points'] = 10_000
    return {'context_runtime': runtime_flags}


def _messages():
    return [
        {'id': 1, 'role': 'user', 'content': 'Anh muốn làm Phase 8 và phải giữ rollback riêng.'},
        {'id': 2, 'role': 'assistant', 'content': 'Đã hoàn thành Phase 7 trong server/runtime.py.'},
        {
            'id': 3,
            'role': 'user',
            'content': 'Chốt dùng memory có source. Câu hỏi còn lại là rollout bao nhiêu?',
        },
        {'id': 4, 'role': 'user', 'content': 'Làm tiếp Phase 8.'},
    ]


def test_memory_index_rebuild_search_sources_conflicts_and_fallback(tmp_path):
    brain = tmp_path / 'brain'
    identity_file = brain / 'memory' / 'identity.md'
    old_fact = brain / 'memory' / 'facts' / 'contact-old.md'
    new_fact = brain / 'memory' / 'facts' / 'contact-new.md'
    project_file = brain / 'memory' / 'facts' / 'project.md'
    _write(
        identity_file,
        '---\nalways_on: true\ntitle: Identity\n---\n# Identity\nTên người dùng: Anh Bình',
    )
    _write(old_fact, '# Contact\nEmail liên hệ: old@example.com. Khách hàng [[Acme]].')
    _write(new_fact, '# Contact\nEmail liên hệ: new@example.com. Khách hàng [[Acme]].')
    _write(project_file, '# Dự án Acme\nNgân sách quảng cáo cho [[Acme]] là 20 triệu.')
    orig_bytes = old_fact.read_bytes()

    index = MemoryIndex(tmp_path / 'state')
    built_idx = index.rebuild(brain)
    assert built_idx['rebuilt'] is True and built_idx['record_count'] >= 4
    assert index.rebuild(brain)['rebuilt'] is False
    hits = index.retrieve(brain, 'Email liên hệ của Acme là gì?', limit=8)
    assert hits.fallback_required is False
    assert 'exact_keyword_entity' in hits.stages
    assert 'source_file_read' in hits.stages
    assert any(
        'file:memory/facts/contact' in src_ref
        for rec in hits.records
        for src_ref in rec['source_refs']
    )
    assert hits.conflicts
    assert all(entry_item.source_ref.startswith('file:') for entry_item in hits.context_items())
    assert old_fact.read_bytes() == orig_bytes
    assert index.integrity_check(brain)['ok'] is True

    no_hit = index.retrieve(brain, 'Anh có nhớ màu xe của anh không?')
    assert no_hit.fallback_required is True
    assert no_hit.fallback_reason == 'no_relevant_memory'


def test_phase8_gold_set_memory_recall_and_skill_triggers(tmp_path):
    gold = json.loads(
        (ROOT / 'tests' / 'fixtures' / 'phase8_context_gold.json').read_text(encoding='utf-8')
    )
    brain = tmp_path / 'brain'
    for rel_path, body in gold['memory_files'].items():
        _write(brain / rel_path, body)
    for slug, skill in gold['skills'].items():
        _write(
            brain / 'skills' / slug / 'SKILL.md',
            f"---\nname: {slug}\ndescription: {skill['description']}\n---\nBODY_{slug}",
        )

    index = MemoryIndex(tmp_path / 'state')
    recall_count = 0
    for gold_case in gold['memory_cases']:
        hits = index.retrieve(brain, gold_case['query'], limit=6)
        src_refs = [src_ref for rec in hits.records for src_ref in rec['source_refs']]
        recall_count += int(any(gold_case['source'] in src_ref for src_ref in src_refs))
    assert recall_count == len(gold['memory_cases'])

    skill_source = LazySkillSource(CapabilityRegistry(tmp_path / 'state'))
    trigger_count = 0
    for slug, skill in gold['skills'].items():
        selected = skill_source.resolve(brain, skill['query'])
        trigger_count += int(selected.action == 'load' and selected.slug == slug)
    assert trigger_count == len(gold['skills'])


def test_conversation_state_stays_small_traceable_and_rebuilds(tmp_path):
    store = ConversationStateStore(tmp_path / 'state')
    chat_msgs = _messages()
    orig_bytes = json.loads(json.dumps(chat_msgs))
    conv_state = store.rebuild('session-1', tmp_path / 'brain', chat_msgs)
    assert conv_state.goals and conv_state.constraints and conv_state.decisions
    assert conv_state.open_questions
    assert conv_state.artifacts
    assert conv_state.last_completed_step
    for bucket in (
        conv_state.goals,
        conv_state.decisions,
        conv_state.constraints,
        conv_state.artifacts,
    ):
        assert all(entry['source_ref'].startswith('session:session-1:message:') for entry in bucket)
    rebuilt_twice = store.rebuild('session-1', tmp_path / 'brain', chat_msgs)
    assert rebuilt_twice.revision == conv_state.revision
    rebuilt_state = store.rebuild('session-1', tmp_path / 'brain', chat_msgs, force=True)
    assert rebuilt_state.as_dict() == conv_state.as_dict()
    assert chat_msgs == orig_bytes
    assert store.integrity_check()['ok'] is True


# Skills are registered lazily: only manifests are indexed, and exactly one skill body is loaded when
# the request matches it. The unrelated skill's body must not leak into the context.
def test_skill_source_registers_manifests_only_and_loads_one_body(tmp_path):
    brain = tmp_path / 'brain'
    skill = brain / 'skills' / 'webcake' / 'SKILL.md'
    secret_text = 'BODY_MARKER_9f2c Hãy xuất landing page đúng schema Webcake.'
    _write(
        skill,
        '---\nname: Webcake Export\ndescription: Xuất landing page sang Webcake\ngroup: Web\n---\n'
        + secret_text,
    )
    _write(
        brain / 'skills' / 'email' / 'SKILL.md',
        '---\nname: Email Writer\ndescription: Viết email bán hàng\n---\nEMAIL_BODY',
    )

    skill_list = skill_router.list_skill_manifests(brain)
    assert len(skill_list) == 2
    assert secret_text not in json.dumps(skill_list, ensure_ascii=False)
    caps = CapabilityRegistry(tmp_path / 'state')
    skill_source = LazySkillSource(caps)
    refresh_result = skill_source.refresh(brain)
    assert refresh_result['body_loaded_count'] == 0
    found = [
        entry
        for entry in caps.search('xuất landing page Webcake', brain)
        if entry['kind'] == 'skill'
    ]
    assert found and secret_text not in json.dumps(found, ensure_ascii=False)

    selected = skill_source.resolve(brain, 'Hãy xuất landing page sang Webcake')
    assert selected.action == 'load' and selected.slug == 'webcake'
    assert secret_text in selected.context_item.content
    assert 'EMAIL_BODY' not in selected.context_item.content

    # The tool resolver sees the shared registry but must never treat a skill manifest as executable.
    resolved = DeterministicResolver(caps).resolve('xuất landing page Webcake', str(brain))
    assert resolved['selected_count'] == 0
    assert resolved['filtered'].get('capability_kind')


def test_compiler_trims_items_to_budget_and_keeps_source_map(tmp_path):
    caps = CapabilityRegistry(tmp_path / 'state')
    ctx_compiler = ContextCompiler(caps)
    conv_state = ConversationStateStore(tmp_path / 'state').rebuild(
        's', tmp_path / 'brain', _messages()
    )
    hits = ctx_compiler.compile_canary(
        CompileRequest(
            task_id='t',
            step_id='s',
            objective='Làm tiếp Phase 8',
            brain=str(tmp_path / 'brain'),
            channel='dashboard',
            provider='groq',
            model='llama-test',
            model_kind='api',
            hard_max_input_tokens=5000,
            rolling_tpm_remaining=12000,
            reserved_output_tokens=1000,
            context_items=(conv_state.context_item(),),
        ),
        {'selected': [], 'miss_class': ''},
    )
    assert hits.status == 'compiled'
    assert hits.trace_report['selected_context_ids'] == ['conversation_state']
    assert 'conversation_state' in hits.capsule.source_map
    assert hits.capsule.source_map['conversation_state']['trust'] == 'transcript_projection'


@pytest.mark.parametrize(
    'feature,expected_flags',
    [
        ('conversation_state_canary', (True, True)),
        ('memory_canary', (False, True)),
        ('lazy_skill_canary', (True, True)),
    ],
)
# Each canary switches on only its own source (conversation state, memory or lazy skills), and the
# base prompt builder is asked for exactly the matching flags. The skill router stays in the base
# anyway: it only names skills (stable and cheap), the source adds a body when it is sure.
def test_three_phase8_canaries_work_independently(tmp_path, feature, expected_flags):
    brain = tmp_path / 'brain'
    _write(brain / 'memory' / 'facts' / 'contact.md', '# Contact\nEmail Acme: hello@acme.test')
    _write(
        brain / 'skills' / 'webcake' / 'SKILL.md',
        '---\nname: Webcake\ndescription: Xuất landing page Webcake\n---\nLàm đúng schema Webcake.',
    )
    caps = CapabilityRegistry(tmp_path / 'state')
    ctx_compiler = ContextCompiler(caps)
    runtime_flags = ObserveRuntime(tmp_path / 'state', settings_reader=lambda: _settings(feature))
    ctx_canary = AdaptiveContextCanary(
        tmp_path / 'state', caps, ctx_compiler, runtime_flags, lambda: _settings(feature)
    )
    objective = {
        'conversation_state_canary': 'Làm tiếp Phase 8',
        'memory_canary': 'Email Acme là gì?',
        'lazy_skill_canary': 'Xuất landing page Webcake',
    }[feature]
    calls = []

    def base(include_memory, include_skills):
        calls.append((include_memory, include_skills))
        return 'Naota base contract'

    canary_plan = ctx_canary.prepare(
        None,
        objective,
        brain,
        'session-1',
        _messages(),
        'dashboard',
        'groq',
        'llama-test',
        'api',
        base,
    )
    assert canary_plan.action == 'use', canary_plan
    assert calls[-1] == expected_flags
    applied_flags = {
        'conversation_state_canary': canary_plan.state_applied,
        'memory_canary': canary_plan.memory_applied,
        'lazy_skill_canary': canary_plan.skill_applied,
    }
    assert applied_flags[feature] is True
    assert sum(bool(entry) for entry in applied_flags.values()) == 1


# Out of the box every canary has 0 allocation, so the legacy path runs and no index database is
# even created.
def test_phase8_defaults_are_off_and_open_no_sources(tmp_path):
    ctx_runtime = config._DEFAULT['context_runtime']
    for flag in ('conversation_state_canary', 'memory_canary', 'lazy_skill_canary'):
        assert ctx_runtime[flag]['allocation_basis_points'] == 0
    caps = CapabilityRegistry(tmp_path / 'state')
    runtime_flags = ObserveRuntime(
        tmp_path / 'state', settings_reader=lambda: {'context_runtime': {'mode': 'shadow'}}
    )
    ctx_canary = AdaptiveContextCanary(
        tmp_path / 'state',
        caps,
        ContextCompiler(caps),
        runtime_flags,
        lambda: {'context_runtime': {'mode': 'shadow'}},
    )
    canary_plan = ctx_canary.prepare(
        None,
        'hello',
        tmp_path / 'brain',
        's',
        [],
        'dashboard',
        'groq',
        'llama-test',
        'api',
        lambda _m, _s: 'base',
    )
    assert canary_plan.action == 'legacy'
    assert not (tmp_path / 'state' / 'memory_index.db').exists()
    assert not (tmp_path / 'state' / 'conversation_state.db').exists()


# The small adaptive base prompt must not wrap the full CLAUDE.md prompt around itself.
def test_phase8_small_base_leaves_full_claude_prompt_unwrapped(tmp_path, monkeypatch):
    import main

    brain = tmp_path / 'brain'
    brain.mkdir()
    claude_md = tmp_path / 'CLAUDE.md'
    claude_md.write_text('FULL_CLAUDE_MARKER_MUST_NOT_LOAD', encoding='utf-8')
    monkeypatch.setattr(main, 'CLAUDE_MD_PATH', claude_md)
    small_prompt = main.build_adaptive_source_prompt(str(brain), False, False)
    assert '# Naota adaptive source contract' in small_prompt
    assert 'FULL_CLAUDE_MARKER_MUST_NOT_LOAD' not in small_prompt


# The adaptive base stays tiny however large the legacy prompt (CLAUDE.md plus memory) grows.
def test_phase8_small_base_size_ignores_legacy_prompt_growth(tmp_path, monkeypatch):
    import main

    brain = tmp_path / 'brain'
    brain.mkdir()
    claude_md = tmp_path / 'CLAUDE.md'
    claude_md.write_text('LEGACY_INSTRUCTION ' * 2500, encoding='utf-8')
    _write(brain / 'memory' / 'MEMORY.md', '- [Fact](facts/a.md) - ' + 'chi tiết ' * 1000)
    monkeypatch.setattr(main, 'CLAUDE_MD_PATH', claude_md)
    monkeypatch.setattr(main.system_sync, 'ensure_synced', lambda _root: None)
    monkeypatch.setattr(main.system_sync, 'mirror_skills', lambda _root: None)
    legacy_prompt = main.build_system_prompt(str(brain))
    adaptive_prompt = main.build_adaptive_source_prompt(str(brain), False, False)
    assert len(adaptive_prompt) < len(legacy_prompt) * 0.05


# CI runs each file as a script, not through pytest. Without this block the file would only define
# functions and exit 0, a "green" test that never ran a single assertion.
if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
