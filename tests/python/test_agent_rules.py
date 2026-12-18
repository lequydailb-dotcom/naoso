"""Owner rules survive self-learning (incident).

    python tests/run.py agent_rules     (no network)

The owner told an agent "messages sent on Zalo must not use markdown". A few learning rounds later
the rule was gone. These tests pin the four fixes:
1. A rule the owner gives in chat (`NAOTA_RULE:`) lands in "## Luật chủ dặn" and is never evicted.
2. `NAOTA_LESSON` keeps rotating through its 15-line window without touching owner rules.
3. The guard refuses any write that drops a line the owner wrote.
4. A `NAOTA_RULE` from a turn the owner did not speak in is stored only as a lesson that passes
   the evidence check (lesson_format); a bare one-sentence rule there is dropped.
(The learn-engine side, op=update only adding rules, is in test_learn_agent_workflow.py.)"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
from pathlib import Path


# Private-chat lessons now land in the resonance store (T3 part L); point it at a temp folder so the
# real machine's data is never touched.
os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-agent-rules-')

import agent_lessons  # noqa: E402
import agent_rules  # noqa: E402
import main  # noqa: E402

ZALO_NO_MD_RULE = 'Nhắn Zalo thì không dùng markdown.'


def test_merge_bullets_keeps_text_outside_the_section():
    doc_text = '# Ghi chú tay\n- Khách quen tên Ba.\n\n## Khác\n- giữ nguyên'
    merged = agent_rules.merge_bullets(doc_text, agent_rules.OWNER_RULES_HEADER, [ZALO_NO_MD_RULE])
    assert (
        '# Ghi chú tay' in merged and '- Khách quen tên Ba.' in merged and '- giữ nguyên' in merged
    )
    assert f'{agent_rules.OWNER_RULES_HEADER}\n- {ZALO_NO_MD_RULE}' in merged


def test_merge_bullets_dedupes_and_caps_only_when_asked():
    doc_text = ''
    for n in range(40):
        doc_text = agent_rules.merge_bullets(doc_text, '## X', [f'luật {n}'])
    doc_text = agent_rules.merge_bullets(doc_text, '## X', ['LUẬT 39!'])
    assert sum(1 for l in doc_text.splitlines() if l.startswith('- ')) == 40, 'no cap = keep all'
    capped = agent_rules.merge_bullets(doc_text, '## X', ['luật mới'], cap=5)
    assert sum(1 for l in capped.splitlines() if l.startswith('- ')) == 5


def test_extract_rules_strips_marker_from_output():
    rules, cleaned = agent_rules.extract_rules(f'Dạ em nhớ rồi.\nNAOTA_RULE: {ZALO_NO_MD_RULE}\n')
    assert rules == [ZALO_NO_MD_RULE]
    assert 'NAOTA_RULE' not in cleaned and 'Dạ em nhớ rồi.' in cleaned
    assert agent_rules.extract_rules('không có gì') == ([], 'không có gì')


def test_guard_catches_a_dropped_owner_line():
    old = f'Bạn là nhân viên.\n\n## Điều cấm\n- {ZALO_NO_MD_RULE}\n\n## Bổ sung (tự học)\n- cũ'
    managed_lines = [agent_rules.LEARNED_ADDITIONS_HEADER]
    rewritten = 'Bạn là nhân viên.\n\n## Bổ sung (tự học)\n- mới'
    assert agent_rules.missing_owner_lines(old, rewritten, managed_lines) == [
        '## Điều cấm',
        f'- {ZALO_NO_MD_RULE}',
    ]

    # Naota-managed lines may change freely, and owner lines are allowed to move within the file.
    moved = f'## Điều cấm\n- {ZALO_NO_MD_RULE}\n\nBạn là nhân viên.\n\n## Bổ sung (tự học)\n- mới'
    assert agent_rules.missing_owner_lines(old, moved, managed_lines) == []


def _make_brain(tmp):
    brain_dir = str(Path(tmp) / 'brain-test')
    Path(brain_dir, 'agents').mkdir(parents=True)
    Path(brain_dir, 'agents', 'cham-khach.md').write_text(
        '---\ntype: agent\nname: Chăm khách\nrole: Trả lời khách Zalo\n---\nThân agent.\n',
        encoding='utf-8',
    )
    return brain_dir


def _memory_file(brain_dir):
    return Path(brain_dir, 'memory', 'agents', 'cham-khach', 'MEMORY.md')


def test_prompt_teaches_the_rule_marker():
    with tempfile.TemporaryDirectory() as tmp:
        brain_dir = _make_brain(tmp)
        _mk, sys_prompt, _log, _learn = main._workflow_agent_helpers(brain_dir, tools=None)
        _name, sp, _model, _prov = sys_prompt('cham-khach')
        assert 'NAOTA_RULE' in sp and agent_rules.OWNER_RULES_HEADER in sp


# The incident end to end: a rule is given in chat, then 30 lessons follow, and the rule is still there.
def test_owner_rule_survives_many_lessons():
    with tempfile.TemporaryDirectory() as tmp:
        brain_dir = _make_brain(tmp)
        merged = main._ket_luot_agent(
            brain_dir,
            'cham-khach',
            'Từ giờ nhắn Zalo đừng dùng markdown nhé',
            f'Dạ em nhớ rồi.\nNAOTA_RULE: {ZALO_NO_MD_RULE}\n',
        )
        assert 'NAOTA_RULE' not in merged and 'Dạ em nhớ rồi.' in merged
        for n in range(30):
            main._ket_luot_agent(
                brain_dir,
                'cham-khach',
                f'việc {n}',
                f'xong {n}\nNAOTA_LESSON: when: việc số {n} | do: Bài học số {n} | '
                f'evidence: kết quả lượt {n}\n',
            )
        doc_text = _memory_file(brain_dir).read_text(encoding='utf-8')
        assert f'- {ZALO_NO_MD_RULE}' in doc_text, doc_text

        # Design 8.1 (T3 part L): a private chat's NAOTA_LESSON now goes to the lesson store under the scope
        # `dm:<agent_key>`, not to MEMORY.md, so private lessons cannot leak into team turns. The owner's rule
        # still stays in MEMORY.md as before.
        assert 'Bài học số' not in doc_text, 'dm lessons no longer go to MEMORY.md'
        agent_key = main._dm_agent_key(brain_dir, 'cham-khach')
        hits = [
            row['text']
            for row in agent_lessons.lessons(
                main._resonance_store(), agent_key, scope=f'dm:{agent_key}'
            )
        ]
        assert any('Bài học số 29' in hit for hit in hits) and len(hits) == 30, hits

        # And the rule reaches the agent's prompt on its next run.
        _mk, sys_prompt, _log, _learn = main._workflow_agent_helpers(brain_dir, tools=None)
        assert ZALO_NO_MD_RULE in sys_prompt('cham-khach')[1]


# A NAOTA_RULE from a turn where the owner said nothing is not trusted as the owner's rule: what the
# agent read there may be a customer message or a web page. It can only be kept as a lesson that
# passes the evidence check.
SHAPED_RULE_TEXT = (
    'when: replying on Zalo | do: send plain text, no markdown '
    '| evidence: the customer saw raw asterisks in this run'
)


# A workflow step has no owner talking to it, so a one-sentence rule there is dropped, not kept as a lesson.
def test_bare_rule_without_owner_message_is_not_stored():
    with tempfile.TemporaryDirectory() as tmp:
        brain_dir = _make_brain(tmp)
        _mk, _sp, _log, learn_fn = main._workflow_agent_helpers(brain_dir, tools=None)
        merged = learn_fn('cham-khach', f'kết quả bước\nNAOTA_RULE: {ZALO_NO_MD_RULE}\n')
        assert 'NAOTA_RULE' not in merged and 'kết quả bước' in merged
        doc_text = (
            _memory_file(brain_dir).read_text(encoding='utf-8')
            if _memory_file(brain_dir).exists()
            else ''
        )
        assert (
            ZALO_NO_MD_RULE not in doc_text and agent_rules.OWNER_RULES_HEADER not in doc_text
        ), doc_text


def test_rule_with_evidence_without_owner_message_becomes_a_lesson():
    with tempfile.TemporaryDirectory() as tmp:
        brain_dir = _make_brain(tmp)
        _mk, _sp, _log, learn_fn = main._workflow_agent_helpers(brain_dir, tools=None)
        merged = learn_fn('cham-khach', f'kết quả bước\nNAOTA_RULE: {SHAPED_RULE_TEXT}\n')
        assert 'NAOTA_RULE' not in merged
        doc_text = _memory_file(brain_dir).read_text(encoding='utf-8')
        assert agent_rules.OWNER_RULES_HEADER not in doc_text
        assert (
            main._BAI_HOC_HEADER in doc_text and 'send plain text, no markdown' in doc_text
        ), doc_text


# A lesson without evidence and a bare rule are both dropped, and neither marker may reach {{prev}} or the UI.
def test_dropped_lines_never_leak_into_a_step_output():
    with tempfile.TemporaryDirectory() as tmp:
        brain_dir = _make_brain(tmp)
        _mk, _sp, _log, learn_fn = main._workflow_agent_helpers(brain_dir, tools=None)
        for tail in (
            'NAOTA_LESSON: always be careful\n',
            f'NAOTA_LESSON: always be careful\nNAOTA_RULE: {ZALO_NO_MD_RULE}\n',
        ):
            merged = learn_fn('cham-khach', 'kết quả bước\n' + tail)
            assert merged == 'kết quả bước', merged


# Private chat path: a turn with no owner message (the assistant's own wake-up) stores a bare rule
# neither as an owner rule nor as a lesson; one with a situation and evidence is kept as a lesson.
def test_private_chat_turn_without_owner_message_gates_rules():
    with tempfile.TemporaryDirectory() as tmp:
        brain_dir = _make_brain(tmp)
        merged = main._ket_luot_agent(
            brain_dir, 'cham-khach', '', f'Dạ.\nNAOTA_RULE: {ZALO_NO_MD_RULE}\n'
        )
        assert 'NAOTA_RULE' not in merged and 'Dạ.' in merged
        doc_text = (
            _memory_file(brain_dir).read_text(encoding='utf-8')
            if _memory_file(brain_dir).exists()
            else ''
        )
        assert (
            ZALO_NO_MD_RULE not in doc_text and agent_rules.OWNER_RULES_HEADER not in doc_text
        ), doc_text
        agent_key = main._dm_agent_key(brain_dir, 'cham-khach')
        hits = (
            [
                row['text']
                for row in agent_lessons.lessons(
                    main._resonance_store(), agent_key, scope=f'dm:{agent_key}'
                )
            ]
            if agent_key
            else []
        )
        assert not any(ZALO_NO_MD_RULE in hit for hit in hits), hits
        main._ket_luot_agent(brain_dir, 'cham-khach', '', f'Dạ.\nNAOTA_RULE: {SHAPED_RULE_TEXT}\n')
        agent_key = main._dm_agent_key(brain_dir, 'cham-khach')
        hits = [
            row['text']
            for row in agent_lessons.lessons(
                main._resonance_store(), agent_key, scope=f'dm:{agent_key}'
            )
        ]
        assert any('send plain text, no markdown' in hit for hit in hits), hits
        doc_text = (
            _memory_file(brain_dir).read_text(encoding='utf-8')
            if _memory_file(brain_dir).exists()
            else ''
        )
        assert agent_rules.OWNER_RULES_HEADER not in doc_text, doc_text


def test_memory_write_refuses_to_drop_owner_lines():
    with tempfile.TemporaryDirectory() as tmp:
        brain_dir = _make_brain(tmp)
        mem_text = _memory_file(brain_dir)
        mem_text.parent.mkdir(parents=True)
        mem_text.write_text(
            f'{agent_rules.OWNER_RULES_HEADER}\n- {ZALO_NO_MD_RULE}\n', encoding='utf-8'
        )
        before = mem_text.read_text(encoding='utf-8')

        # Simulates a future bug in the merge step that loses the owner's section; the guard must refuse it.
        orig = agent_rules.merge_bullets
        try:
            agent_rules.merge_bullets = (
                lambda doc_text, header, items, cap=None, **_kw: f'{header}\n- '
                + '\n- '.join(items)
            )
            main._ghi_bai_hoc(brain_dir, 'cham-khach', ['bài học mới'])
        finally:
            agent_rules.merge_bullets = orig
        assert mem_text.read_text(encoding='utf-8') == before, 'guard must refuse the write'
        main._ghi_bai_hoc(brain_dir, 'cham-khach', ['bài học mới'])
        doc_text = mem_text.read_text(encoding='utf-8')
        assert f'- {ZALO_NO_MD_RULE}' in doc_text and '- bài học mới' in doc_text


# CI runs each file as a script, not through pytest; without this block the file would define
# functions and exit 0 without ever running an assertion.
if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('skipped: pytest not installed')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
