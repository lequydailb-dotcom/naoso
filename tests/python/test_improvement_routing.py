"""M4 routing: patches that touch only a skill's description, and the evaluator that
replays the main chat's skill routing (skill_finder)."""

from _paths import ROOT, SERVER  # noqa: F401

import unittest

import improvement_routing as R

SKILL = (
    b'---\nname: Bao cao doi soat\ndescription: Lap bao cao tong hop\ngroup: Finance\n---\n'
    b'# Body\nReconcile rows.\n'
)
NEW_DESCRIPTION = 'Doi soat bang so lieu'
DEFAULT_DESCRIPTIONS = {
    'bao-cao': 'Lap bao cao tong hop',
    'viet-email': 'Soan thu gui khach hang',
    'lich-hop': 'Xep lich hop voi doi tac',
}
EMAIL_QUERY = 'viet email cho khach hang'


def manifests(**descriptions):
    texts = dict(DEFAULT_DESCRIPTIONS, **descriptions)
    return [
        {'slug': slug, 'name': slug, 'description': text, 'group': 'Chung'}
        for slug, text in texts.items()
    ]


def _case(query, expected, kind):
    return {'query': query, 'expected': expected, 'kind': kind}


class PatchDescriptionTests(unittest.TestCase):
    def test_only_the_description_value_changes(self):
        patched = R.patch_description(SKILL, 'Doi soat ma hang va so tien giua hai bang')
        head = b'---\nname: Bao cao doi soat\ndescription: "Doi soat ma hang'
        tail = b'group: Finance\n---\n# Body\nReconcile rows.\n'
        self.assertTrue(patched.startswith(head))
        self.assertTrue(patched.endswith(tail))

    def test_crlf_files_keep_their_line_endings(self):
        patched = R.patch_description(SKILL.replace(b'\n', b'\r\n'), NEW_DESCRIPTION)
        # With every CRLF removed, no bare LF may be left over.
        self.assertNotIn(b'\n', patched.replace(b'\r\n', b''))
        self.assertTrue(patched.endswith(b'# Body\r\nReconcile rows.\r\n'))

    def test_refuses_what_it_cannot_edit_safely(self):
        unsafe_files = {
            'missing': b'---\nname: x\n---\nBody\n',
            'block': b'---\nname: x\ndescription: |\n  long text\n---\nBody\n',
            'continued': b'---\nname: x\ndescription: first\n  second line\n---\nBody\n',
            'twice': b'---\ndescription: a\ndescription: b\n---\nBody\n',
            'no-frontmatter': b'Body only\n',
        }
        for name, raw in unsafe_files.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                R.patch_description(raw, NEW_DESCRIPTION)
        # Empty, one past the 1,024 cap, and a trigger phrase instead of a description.
        for bad in ('', 'x' * 1025, 'Kích hoạt khi người dùng muốn báo cáo'):
            with self.subTest(bad=bad[:20]), self.assertRaises(ValueError):
                R.patch_description(SKILL, bad)


class RoutingEvaluatorTests(unittest.TestCase):
    def test_route_matches_lazy_router_decisions(self):
        self.assertEqual(R.route(EMAIL_QUERY, manifests())['slug'], 'viet-email')
        self.assertEqual(R.route('thoi tiet hom nay the nao', manifests())['action'], 'none')

    def test_route_is_the_main_chat_decision_of_skill_finder(self):
        import skill_finder

        index = skill_finder.index_from_manifests(manifests())
        for query in (EMAIL_QUERY, 'doi soat cong no khach hang', 'thoi tiet hom nay'):
            chat_decision = skill_finder.decision(skill_finder.choose(index, query))
            self.assertEqual(R.route(query, manifests()), chat_decision)
        # Only descriptions count: a body (or a learned request) is invisible to the evaluator.
        with_bodies = [dict(item, body='x') for item in manifests()]
        self.assertEqual(R.route(EMAIL_QUERY, with_bodies), R.route(EMAIL_QUERY, manifests()))
        self.assertEqual(R.route(EMAIL_QUERY, manifests())['action'], 'load')

    def test_labels_cover_every_outcome(self):
        load = {'action': 'load', 'slug': 'a'}
        nothing = {'action': 'none', 'slug': ''}
        fallback = {'action': 'fallback', 'slug': ''}
        offered = {'action': 'suggest', 'slug': 'b', 'suggested': ['b', 'a']}
        preloaded = {'action': 'load', 'slug': 'b', 'suggested': ['b', 'a']}
        table = (
            ('a', load, 'correct'),
            ('b', load, 'wrong_skill'),
            ('', load, 'unnecessary'),
            ('a', nothing, 'missed'),
            ('', nothing, 'correct'),
            ('a', fallback, 'deferred'),
            ('b', offered, 'correct'),
            ('a', offered, 'deferred'),
            ('c', offered, 'wrong_skill'),
            ('', offered, 'unnecessary'),
            ('a', preloaded, 'wrong_skill'),
        )
        for expected, decision, label in table:
            self.assertEqual(R.label({'expected': expected}, decision), label)

    def test_better_description_wins_positive_cases_without_regressions(self):
        positives = (
            'doi soat ma hang giua hai bang',
            'doi soat so tien thanh toan',
            'doi soat don hang ton kho',
            'doi soat cong no khach hang',
            'doi soat hoa don nha cung cap',
        )
        cases = [_case(query, 'bao-cao', 'positive') for query in positives]
        cases.append(_case('thoi tiet hom nay', '', 'negative'))
        cases.append(_case('soan thu cam on khach hang', 'viet-email', 'competing'))
        proposed = 'Doi soat ma hang, so tien, don hang, cong no, hoa don'
        report = R.evaluate(cases, manifests(), 'bao-cao', proposed)
        self.assertEqual(report['outcomes']['win'], 5)
        self.assertEqual(report['required_loss_count'], 0)
        expected_flags = {
            'mechanical_verdict': 'eligible',
            'native_cli_routing': 'not_measured',
            'business_eligibility': 'unverified',
        }
        for field, value in expected_flags.items():
            self.assertEqual(report[field], value)

    def test_description_that_steals_another_skill_is_rejected(self):
        competing = _case('gui thu cam on khach hang', 'viet-email', 'competing')
        self.assertEqual(R.route(competing['query'], manifests())['slug'], 'viet-email')
        report = R.evaluate(
            [competing], manifests(), 'bao-cao', 'Gui thu cam on khach hang moi tuan'
        )
        self.assertGreater(report['required_loss_count'], 0)
        self.assertEqual(report['mechanical_verdict'], 'rejected')

    def test_case_validation_is_closed(self):
        good = _case('q one', '', 'negative')
        known = {'bao-cao'}
        bad_sets = (
            [],
            [_case('q', 'bao-cao', 'negative')],
            [_case('q', '', 'positive')],
            [_case('q', 'unknown-skill', 'competing')],
            [good, dict(good)],
            [dict(good, extra=1)],
        )
        for bad in bad_sets:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                R.validate_cases(bad, known)
        with self.assertRaises(PermissionError):
            R.evaluate([good], manifests(), 'missing-skill', 'Doi soat')
        # A positive-only set with nothing guarding against regressions is refused.
        with self.assertRaisesRegex(ValueError, 'regression'):
            R.validate_cases([_case('q two', 'bao-cao', 'positive')], known)


if __name__ == '__main__':
    unittest.main()
