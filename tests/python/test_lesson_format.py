"""Lessons must carry evidence (lesson_format, modelled on Harness2's experience library).

    python tests/run.py lesson_format     (no network)

A `NAOTA_LESSON` line is kept only when it names the situation, the action, and what the run
actually showed. These tests pin down the parser, the stored form, the dedupe key, and the
memory file merge that lifts a lesson to the top once it is confirmed again.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

import agent_lessons as AL  # noqa: E402
import agent_rules  # noqa: E402
import lesson_format as LF  # noqa: E402

REVENUE_FIRST = 'when: chủ hỏi doanh thu | do: lấy số từ POS | evidence: lần một chủ sửa số'
REVENUE_SECOND = 'when: chủ hỏi doanh thu | do: lấy số từ POS | evidence: lần hai POS trả số khác'


def bullet_lines(markdown):
    return [line for line in markdown.splitlines() if line.startswith('- ')]


def test_three_labelled_parts_are_parsed():
    line = (
        'when: the owner asks for revenue | do: read it from the POS '
        '| evidence: my estimate was 12% off'
    )
    assert LF.parse(line) == {
        'cue': 'the owner asks for revenue',
        'action': 'read it from the POS',
        'evidence': 'my estimate was 12% off',
    }


def test_vietnamese_labels_any_case_and_accents():
    parsed = LF.parse(
        'Khi: chủ hỏi doanh thu | LÀM: lấy số từ POS | Bằng chứng: số tự tính lệch 12%'
    )
    assert parsed
    assert parsed['cue'] == 'chủ hỏi doanh thu'
    assert parsed['evidence'] == 'số tự tính lệch 12%'
    # The same labels typed without accents still count.
    assert LF.parse('khi: chu hoi doanh thu | lam: lay so tu POS | bang chung: so tu tinh lech 12%')


def test_a_lesson_without_evidence_is_refused():
    table_rule = 'when: sending a report | do: use a table'
    refused = (
        'Chủ thích báo cáo dạng bảng.',
        table_rule,
        table_rule + ' | evidence:',
        table_rule + ' | evidence: none',
        table_rule + ' | evidence: không có',
        table_rule + ' | evidence: ok',
        'do: use a table | evidence: the owner rewrote the list as a table',
        'note: x | when: sending a report | do: use a table | evidence: the owner rewrote it',
    )
    for line in refused:
        assert LF.parse(line) is None, line
    assert LF.accept(['Chủ thích báo cáo dạng bảng.']) == []


def test_a_pipe_inside_a_part_stays_in_it_and_colons_are_kept():
    parsed = LF.parse(
        'when: the report runs at 8:00 | do: check the export first | evidence: the 8:00 run read '
        'an empty file | the 8:05 run did not'
    )
    assert parsed['cue'] == 'the report runs at 8:00'
    assert parsed['evidence'] == 'the 8:00 run read an empty file | the 8:05 run did not'


def test_stored_form_and_length_cap():
    messy = (
        'When:  A shop export  | Do: use Net |  Evidence: Gross minus Net equalled the discounts '
    )
    assert LF.accept([messy]) == [
        'when: A shop export | do: use Net | evidence: Gross minus Net equalled the discounts'
    ]

    every_part_long = 'when: ' + 's' * 200 + ' | do: ' + 'a' * 200 + ' | evidence: ' + 'e' * 200
    stored = LF.accept([every_part_long])[0]
    assert len(stored) <= LF.TEXT_MAX
    assert stored.startswith('when: s')
    assert '| do: a' in stored and '| evidence: e' in stored

    # A short cue leaves room for the whole action.
    stored = LF.accept(['when: short cue | do: ' + 'a' * 120 + ' | evidence: ' + 'e' * 300])[0]
    assert ('a' * 120) in stored and len(stored) <= LF.TEXT_MAX


def test_dedupe_key_ignores_evidence_and_leaves_other_text_whole():
    first, second = LF.dedup_text(REVENUE_FIRST), LF.dedup_text(REVENUE_SECOND)
    assert first == second == 'when: chủ hỏi doanh thu | do: lấy số từ POS'
    assert LF.dedup_text('Bài học cũ một dòng.') == 'Bài học cũ một dòng.'


def test_a_long_lesson_keeps_one_dedupe_key_whatever_its_evidence():
    cue, action = 's' * 160, 'a' * 163
    with_short_evidence = LF.accept(
        [f'when: {cue} | do: {action} | evidence: the owner corrected it']
    )[0]
    long_evidence = 'the POS export showed Net below Gross ' * 2
    with_long_evidence = LF.accept([f'when: {cue} | do: {action} | evidence: ' + long_evidence])[0]
    assert len(with_short_evidence) <= LF.TEXT_MAX and len(with_long_evidence) <= LF.TEXT_MAX
    assert LF.dedup_text(with_short_evidence) == LF.dedup_text(with_long_evidence)
    assert AL.text_key(with_short_evidence) == AL.text_key(with_long_evidence)
    assert 'evidence: the owner corrected it' in with_short_evidence


def test_memory_section_moves_a_confirmed_lesson_up_and_keeps_new_evidence():
    def merge(existing, lessons):
        return agent_rules.merge_bullets(
            existing, '## L', lessons, cap=15, key=LF.dedup_text, refresh=True
        )

    memory = merge('', [REVENUE_FIRST, 'bài học khác'])
    # Same cue and action, different case and a trailing period, newer evidence.
    confirmed = 'when: Chủ hỏi doanh thu. | do: lấy số từ POS | evidence: lần hai POS trả số khác'
    memory = merge(memory, [confirmed])
    assert bullet_lines(memory) == ['- bài học khác', '- ' + confirmed]


def test_owner_rules_merge_is_unchanged():
    rules = agent_rules.merge_bullets('', '## R', ['Luật một.', 'Luật hai.'])
    rules = agent_rules.merge_bullets(rules, '## R', ['LUẬT MỘT'])
    assert bullet_lines(rules) == ['- Luật một.', '- Luật hai.']


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('skipped: pytest not installed')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
