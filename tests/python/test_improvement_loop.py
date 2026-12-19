"""The self-learning loop driven by fake engines.

Covers the stage order, the wall between tuning and sealed cases, the rule that the
baseline wins ties against no real change, fallbacks, and the paired report.
"""

from _paths import ROOT, SERVER  # noqa: F401

import unittest

import improvement_loop as L

BASE = 'Match the records and answer with the code.'


def cases(n_tuning=4, n_qual=6):
    """Tuning and sealed cases; every one is solved only by a skill mentioning RULE-A."""
    tuning = [
        L.Case(f't{i}', f'tf{i}', 'tuning', f'TUNING TASK {i} needs RULE-A', 'A')
        for i in range(n_tuning)
    ]
    sealed = [
        L.Case(f'q{i}', f'qf{i}', 'qualification', f'SEALED TASK {i} needs RULE-A', 'A')
        for i in range(n_qual)
    ]
    return tuning + sealed


def solve(skill, prompt):
    return 'A' if 'RULE-A' in skill else '?'


def check(case, output):
    correct = output.strip() == case.answer
    return {
        'pass': correct,
        'score': 1.0 if correct else 0.0,
        'feedback': 'correct' if correct else f'expected {case.answer}',
    }


def current_skill(instructions):
    """The skill text the loop placed between the <current> tags."""
    return instructions.split('<current>\n', 1)[1].split('\n</current>', 1)[0]


def counting_solver(log):
    def solve_and_log(skill, prompt):
        log.append(prompt)
        return solve(skill, prompt)

    return solve_and_log


def sealed_prompts(log):
    return [prompt for prompt in log if prompt.startswith('SEALED')]


class Improver:
    """Appends one rule to the current skill; the first `broken` replies have no tags."""

    def __init__(self, add='RULE-A', broken=0):
        self.seen = []
        self.add = add
        self.broken = broken

    def __call__(self, instructions):
        self.seen.append(instructions)
        if self.broken:
            self.broken -= 1
            return 'no tags here'
        return f'<skill>{current_skill(instructions)}\nAlways apply {self.add}.</skill>'


def make_loop(solver=solve, improver=None, case_list=None, **options):
    return L.Loop(
        cases() if case_list is None else case_list,
        solve=solver,
        improve=Improver() if improver is None else improver,
        check=check,
        **options,
    )


class LoopTests(unittest.TestCase):
    def test_sequential_shape_and_choice(self):
        outcome = make_loop(width=2).run(BASE, k=1, qualification_repeats=2)
        self.assertEqual(list(outcome.tuning), ['base', 'inv1', 'dom1', 'c1'])
        # Both candidates beat the baseline equally; a tie goes to the composition.
        self.assertEqual(outcome.chosen, 'c1')
        self.assertEqual(outcome.report['verdict'], 'helped')
        self.assertEqual(outcome.report['outcomes'], {'win': 6, 'tie': 0, 'loss': 0})
        self.assertEqual(outcome.calls, {'solve': 4 * 4 + 6 * 2 * 2, 'improve': 3})

    def test_improver_never_sees_qualification(self):
        improver = Improver()
        make_loop(improver=improver).run(BASE, k=2)
        self.assertTrue(improver.seen)
        self.assertFalse(any('SEALED TASK' in text for text in improver.seen))
        self.assertTrue(any('TUNING TASK' in text for text in improver.seen))

    def test_baseline_preserved_when_nothing_beats_it(self):
        # RULE-B is a change, but it does not fix the failing cases.
        outcome = make_loop(improver=Improver(add='RULE-B')).run(BASE, k=1)
        self.assertEqual((outcome.chosen, outcome.report['verdict']), ('base', 'keep_base'))
        # With no candidate worth testing, no sealed case is used up.
        self.assertEqual(outcome.qualification, [])

    def test_broken_improver_output_retries_then_falls_back(self):
        outcome = make_loop(improver=Improver(broken=10)).run(BASE, k=1)
        self.assertTrue(all(note.startswith('fell_back') for note in outcome.notes.values()))
        self.assertEqual(outcome.versions['c1'], BASE)
        # Three stages, each tried once and retried once.
        self.assertEqual(outcome.calls['improve'], 6)

    def test_engine_errors_drop_the_pair_and_too_many_fail_the_run(self):
        def sealed_zero_times_out(skill, prompt):
            if 'SEALED TASK 0' in prompt:
                raise TimeoutError('slow')
            return solve(skill, prompt)

        outcome = make_loop(sealed_zero_times_out).run(BASE, k=1)
        report = outcome.report
        self.assertEqual((report['dropped_pairs'], sum(report['outcomes'].values())), (2, 5))
        # Both arms in both repeats errored; they are counted as errors, never as wrong.
        self.assertEqual(report['engine_errors'], 4)

        timed_out = []

        def one_tuning_timeout(skill, prompt):
            if 'TUNING TASK 0' in prompt and not timed_out:
                timed_out.append(1)
                raise TimeoutError('slow')
            return solve(skill, prompt)

        # A single timeout in the tuning roll is unknown, not a miss, and not fatal.
        outcome = make_loop(one_tuning_timeout).run(BASE, k=1)
        self.assertEqual(outcome.tuning['base'], 0.0)
        self.assertEqual(outcome.chosen, 'c1')

        def signed_out(skill, prompt):
            raise ConnectionError('not signed in')

        with self.assertRaises(L.EngineUnavailable):
            make_loop(signed_out).run(BASE, k=1)

    def test_early_halt_ends_the_sealed_comparison_once_it_is_clear(self):
        prompts = []
        solver = counting_solver(prompts)

        outcome = make_loop(solver, case_list=cases(n_qual=10)).run(BASE, k=1, early_stop=True)
        self.assertEqual(
            (outcome.report['verdict'], outcome.report['repeats'], len(sealed_prompts(prompts))),
            ('helped', 1, 20),
        )
        self.assertEqual(outcome.notes['qualification'], 'early_stop_after_1')

        # A candidate that helps nothing in tuning never reaches the sealed stage.
        prompts.clear()
        unhelpful = make_loop(solver, Improver(add='RULE-B'), cases(n_qual=10))
        self.assertEqual(unhelpful.run(BASE, k=1, early_stop=True).report['verdict'], 'keep_base')

        # Six wins are not yet clear, so a second repeat runs.
        prompts.clear()
        small = make_loop(solver, case_list=cases(n_qual=6)).run(BASE, k=1, early_stop=True)
        self.assertEqual((small.report['repeats'], len(sealed_prompts(prompts))), (2, 24))

    def test_account_owner_abort_stops_the_run(self):
        prompts = []
        with self.assertRaises(L.LoopStopped):
            make_loop(counting_solver(prompts), width=1, stop=lambda: len(prompts) >= 2).run(
                BASE, k=1
            )
        self.assertEqual(len(prompts), 2)

    def test_a_proposal_equal_to_the_baseline_is_never_chosen(self):
        # The unchanged text happens to score better on its re-roll.
        scores = iter([0.0] * 4 + [1.0] * 100)

        def lucky(skill, prompt):
            return 'A' if next(scores) else '?'

        def whitespace_only(instructions):
            return f'<skill>{current_skill(instructions)}  </skill>'

        outcome = make_loop(lucky, whitespace_only, width=1).run(BASE, k=1)
        self.assertEqual((outcome.chosen, outcome.report['verdict']), ('base', 'keep_base'))

    def test_case_rules(self):
        family_reused = cases() + [L.Case('q-dup', 'tf0', 'qualification', 'x', 'A')]
        invalid_sets = (
            (family_reused, 'family_in_both_splits'),
            (cases(n_qual=0), 'both_splits_required'),
            (cases() + [cases()[0]], 'invalid_cases'),
        )
        for case_list, reason in invalid_sets:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                make_loop(case_list=case_list)

    def test_a_regression_on_a_case_the_baseline_received_right_refuses_helped(self):
        def rollout(version, case, repeat, passed):
            return L.Rollout(version, case, repeat, '', passed, 1.0 if passed else 0.0, '', 0.0)

        repeats = (1, 2)
        baseline = [rollout('base', f'q{i}', r, i < 2) for i in range(12) for r in repeats]
        candidate = [rollout('c1', f'q{i}', r, i >= 1) for i in range(12) for r in repeats]
        report = L.paired_report(baseline, candidate)
        self.assertEqual(
            (report['outcomes'], report['regressions']), ({'win': 10, 'tie': 1, 'loss': 1}, ['q0'])
        )
        self.assertLess(report['p_value'], 0.05)
        # A better total does not excuse breaking q0, which the baseline got right.
        self.assertEqual(report['verdict'], 'regression')

    def test_sign_test_and_skill_extraction(self):
        self.assertAlmostEqual(L.sign_test(6, 0), 0.03125)
        self.assertEqual(L.sign_test(0, 0), 1.0)
        self.assertGreater(L.sign_test(4, 2), 0.05)
        self.assertEqual(
            L.extract_skill('x <skill>  a long enough skill text </skill> y'),
            'a long enough skill text',
        )
        for unusable in ('none', '<skill>short</skill>'):
            with self.assertRaises(ValueError):
                L.extract_skill(unusable)


if __name__ == '__main__':
    unittest.main()
