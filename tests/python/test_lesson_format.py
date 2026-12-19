"""Checks for server/lesson_format.py: a lesson is only kept when it has evidence.

Run with `python tests/run.py lesson_format`; no network. (The idea comes from the experience
library in Harness2.)

A `NAOTA_LESSON` line survives only if it states the situation, what to do, and what the run
really showed. Pinned here: the parser, the stored form, the dedupe key, and the merge into a
memory file that moves a lesson to the top when it is confirmed again.
"""

import _paths  # noqa: F401  (puts server/ on sys.path)

import agent_lessons  # noqa: E402
import agent_rules  # noqa: E402
import lesson_format  # noqa: E402

FIRST_SIGHTING = 'when: chủ hỏi doanh thu | do: lấy số từ POS | evidence: lần một chủ sửa số'
SECOND_SIGHTING = 'when: chủ hỏi doanh thu | do: lấy số từ POS | evidence: lần hai POS trả số khác'


def bullets(markdown):
    return [line for line in markdown.splitlines() if line.startswith('- ')]


def stored_form(line):
    """The single text that lesson_format.accept keeps for `line`."""
    return lesson_format.accept([line])[0]


def test_parses_cue_action_and_evidence():
    parts = lesson_format.parse(
        'when: the owner asks for revenue | do: read it from the POS '
        '| evidence: my estimate was 12% off'
    )
    assert parts == {
        'cue': 'the owner asks for revenue',
        'action': 'read it from the POS',
        'evidence': 'my estimate was 12% off',
    }


def test_vietnamese_labels_in_any_case_with_or_without_accents():
    parts = lesson_format.parse(
        'Khi: chủ hỏi doanh thu | LÀM: lấy số từ POS | Bằng chứng: số tự tính lệch 12%'
    )
    assert parts
    assert parts['cue'] == 'chủ hỏi doanh thu'
    assert parts['evidence'] == 'số tự tính lệch 12%'
    # Typed without accents, the labels are still recognised.
    assert lesson_format.parse(
        'khi: chu hoi doanh thu | lam: lay so tu POS | bang chung: so tu tinh lech 12%'
    )


def test_lines_without_real_evidence_are_rejected():
    rule = 'when: sending a report | do: use a table'
    rejected = [
        'Chủ thích báo cáo dạng bảng.',
        rule,
        f'{rule} | evidence:',
        f'{rule} | evidence: none',
        f'{rule} | evidence: không có',
        f'{rule} | evidence: ok',
        # no cue at all
        'do: use a table | evidence: the owner rewrote the list as a table',
        # an unknown label in front
        'note: x | when: sending a report | do: use a table | evidence: the owner rewrote it',
    ]
    for line in rejected:
        assert lesson_format.parse(line) is None, line
    assert lesson_format.accept(['Chủ thích báo cáo dạng bảng.']) == []


def test_pipes_and_colons_inside_a_part_are_kept():
    parts = lesson_format.parse(
        'when: the report runs at 8:00 | do: check the export first | evidence: the 8:00 run read '
        'an empty file | the 8:05 run did not'
    )
    assert parts['cue'] == 'the report runs at 8:00'
    assert parts['evidence'] == 'the 8:00 run read an empty file | the 8:05 run did not'


def test_stored_text_is_tidied_and_capped():
    untidy = (
        'When:  A shop export  | Do: use Net |  Evidence: Gross minus Net equalled the discounts '
    )
    assert lesson_format.accept([untidy]) == [
        'when: A shop export | do: use Net | evidence: Gross minus Net equalled the discounts'
    ]

    long_everywhere = stored_form(
        'when: ' + 's' * 200 + ' | do: ' + 'a' * 200 + ' | evidence: ' + 'e' * 200
    )
    assert len(long_everywhere) <= lesson_format.TEXT_MAX
    assert long_everywhere.startswith('when: s')
    assert '| do: a' in long_everywhere and '| evidence: e' in long_everywhere

    # When the cue is short, the action fits in full.
    short_cue = stored_form('when: short cue | do: ' + 'a' * 120 + ' | evidence: ' + 'e' * 300)
    assert ('a' * 120) in short_cue and len(short_cue) <= lesson_format.TEXT_MAX


def test_dedupe_key_drops_evidence_and_keeps_plain_text():
    key_one = lesson_format.dedup_text(FIRST_SIGHTING)
    key_two = lesson_format.dedup_text(SECOND_SIGHTING)
    assert key_one == key_two == 'when: chủ hỏi doanh thu | do: lấy số từ POS'
    assert lesson_format.dedup_text('Bài học cũ một dòng.') == 'Bài học cũ một dòng.'


def test_long_lesson_has_one_key_whatever_the_evidence():
    head = f"when: {'s' * 160} | do: {'a' * 163} | evidence: "
    brief = stored_form(head + 'the owner corrected it')
    lengthy = stored_form(head + 'the POS export showed Net below Gross ' * 2)
    assert len(brief) <= lesson_format.TEXT_MAX and len(lengthy) <= lesson_format.TEXT_MAX
    assert lesson_format.dedup_text(brief) == lesson_format.dedup_text(lengthy)
    assert agent_lessons.text_key(brief) == agent_lessons.text_key(lengthy)
    assert 'evidence: the owner corrected it' in brief


def test_reconfirmed_lesson_moves_up_with_its_new_evidence():
    def merge_lessons(section, lessons):
        return agent_rules.merge_bullets(
            section, '## L', lessons, cap=15, key=lesson_format.dedup_text, refresh=True
        )

    section = merge_lessons('', [FIRST_SIGHTING, 'bài học khác'])
    # Same cue and action, other casing, a trailing full stop and newer evidence.
    again = 'when: Chủ hỏi doanh thu. | do: lấy số từ POS | evidence: lần hai POS trả số khác'
    section = merge_lessons(section, [again])
    assert bullets(section) == ['- bài học khác', '- ' + again]


def test_owner_rule_merge_behaves_as_before():
    section = agent_rules.merge_bullets('', '## R', ['Luật một.', 'Luật hai.'])
    section = agent_rules.merge_bullets(section, '## R', ['LUẬT MỘT'])
    assert bullets(section) == ['- Luật một.', '- Luật hai.']


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('skipped: pytest not installed')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
