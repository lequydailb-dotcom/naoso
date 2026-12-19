"""Self-learning runs the owner starts by hand.

Covers the example files and their split, protected skills, the rules for applying a
result, recovery after a restart, cancelling, and the HTTP routes.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import tempfile
import unittest
from pathlib import Path

import improvement_loop_runs as R
from improvement_store import ConflictError

SLUG = 'doi-soat'
FRONTMATTER = '---\nname: doi-soat\ndescription: Doi soat don hang\ngroup: Finance\n---\n'
SKILL = FRONTMATTER + 'Match codes and answer JSON.\n'
LEARNED_RULE = 'RULE-A'
# What a run costs in engine calls for 4 tuning and 12 sealed cases (see estimate_calls).
EXPECTED_CALLS = 4 * 4 + 3 + 4 * 12


def never_protected(brain, slug):
    return False


def run_inline(job):
    return job()


def never_spawn(job):
    return None


def seed_examples(root, n=16, family_dup=False, offset=0):
    examples = []
    for index in range(n):
        examples.append(
            {
                'prompt': f'TASK {index} needs {LEARNED_RULE}',
                'expected': {'code': 'A', 'n': index},
                'family': f'f{index + offset}',
            }
        )
    if family_dup:
        examples[1]['family'] = examples[0]['family']
    target = root.joinpath('skills', SLUG, 'examples.json')
    target.write_text(json.dumps(examples), encoding='utf-8')


def engines(brain, seen=None):
    """A solver that only answers right once the rule is in the skill, and an improver."""

    def solve(skill, prompt):
        number = int(prompt.split()[1])
        code = 'A' if LEARNED_RULE in skill else '?'
        return json.dumps({'code': code, 'n': number})

    def improve(instructions):
        if seen is not None:
            seen.append(instructions)
        after_open = instructions.split('<current>\n', 1)[1]
        current_body = after_open.split('\n</current>', 1)[0]
        return f'<skill>{current_body}\nAlways apply {LEARNED_RULE}.</skill>'

    return solve, improve


class LoopRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.brain = self.tmp / 'brain'
        skill_folder = self.brain.joinpath('skills', SLUG)
        skill_folder.mkdir(parents=True)
        self.skill = skill_folder / 'SKILL.md'
        self.skill.write_bytes(SKILL.encode('utf-8'))
        self.protected = set()
        self.seen = []
        self.runs = R.LoopRuns(
            self.tmp / 'state',
            engines=lambda brain: engines(brain, self.seen),
            protected=lambda brain, slug: slug in self.protected,
            spawn=run_inline,
        )

    @property
    def brain_key(self):
        return str(self.brain)

    def begin_run(self, key='start-run-1'):
        return self.runs.start(self.brain_key, SLUG, event_key=key)

    def started_run(self, key):
        return self.runs.get(self.brain_key, self.begin_run(key)['run_id'])

    def runs_without_worker(self, **extra):
        return R.LoopRuns(
            self.tmp / 'state',
            engines=engines,
            protected=never_protected,
            spawn=never_spawn,
            **extra,
        )

    @staticmethod
    def split_sizes(cases):
        tuning = sum(case.split == 'tuning' for case in cases)
        sealed = sum(case.split == 'qualification' for case in cases)
        return tuning, sealed

    def test_example_split_answer_checking_and_call_estimate(self):
        seed_examples(self.brain)
        cases = R.load_cases(self.brain, SLUG)
        self.assertEqual(self.split_sizes(cases), (4, 12))
        # Loading twice gives the very same split.
        self.assertEqual(cases, R.load_cases(self.brain, SLUG))
        self.assertEqual(R.estimate_calls(cases), EXPECTED_CALLS)
        first = cases[0]
        fenced_answer = '```json\n' + json.dumps(first.answer) + '\n```'
        self.assertTrue(R.check(first, fenced_answer)['pass'])
        self.assertEqual(R.check(first, '{"code": "A", "n": -1}')['score'], 0.5)
        # JSON true and 1 are different answers.
        strict_case = R.L.Case('x', 'x', 'tuning', 'p', {'ok': True})
        self.assertFalse(R.check(strict_case, '{"ok": 1}')['pass'])
        # A skill saved on Windows (BOM, CRLF) still splits cleanly.
        windows_saved = '\ufeff---\r\nname: x\r\n---\r\nBody\r\n'
        self.assertEqual(R.split_frontmatter(windows_saved), ('---\nname: x\n---\n', 'Body\n'))
        seed_examples(self.brain, n=12)
        with self.assertRaisesRegex(ValueError, 'examples_count'):
            R.load_cases(self.brain, SLUG)
        seed_examples(self.brain, family_dup=True)
        with self.assertRaisesRegex(ValueError, 'family_repeated'):
            R.load_cases(self.brain, SLUG)

    def test_apply_keeps_the_frontmatter_and_saves_a_backup(self):
        seed_examples(self.brain)
        launched = self.begin_run()
        # Retrying with the same event key returns the same run.
        self.assertEqual(self.begin_run(), launched)
        run_id = launched['run_id']
        run = self.runs.get(self.brain_key, run_id)
        summary = (run['state'], run['result']['chosen'], run['result']['report']['verdict'])
        self.assertEqual(summary, ('done', 'c1', 'helped'))
        # The improver only ever saw the body, never the frontmatter.
        leaked = [
            text for text in self.seen if 'name: doi-soat' in text or 'group: Finance' in text
        ]
        self.assertFalse(any(leaked))
        # Until Apply the skill file is untouched.
        self.assertEqual(self.skill.read_bytes().decode('utf-8'), SKILL)
        applied = self.runs.apply(self.brain_key, run_id)
        new_text = self.skill.read_text(encoding='utf-8')
        self.assertTrue(new_text.startswith(FRONTMATTER))
        self.assertIn(LEARNED_RULE, new_text)
        self.assertNotIn(b'\r\n', self.skill.read_bytes())
        # The backup lives in the state folder, not next to the skill.
        beside_skill = [entry.name for entry in self.skill.parent.iterdir()]
        self.assertFalse(any(name.startswith('SKILL.md.bak') for name in beside_skill))
        backup = next(self.tmp.joinpath('state').rglob(applied['backup']))
        self.assertEqual(backup.read_bytes().decode('utf-8'), SKILL)
        with self.assertRaisesRegex(PermissionError, 'nothing_to_apply'):
            self.runs.apply(self.brain_key, run_id)

    def test_owner_editing_the_skill_mid_run_blocks_apply(self):
        seed_examples(self.brain)
        launched = self.begin_run()
        owner_version = SKILL + 'Owner edit.\n'
        self.skill.write_bytes(owner_version.encode('utf-8'))
        with self.assertRaisesRegex(ConflictError, 'skill_changed'):
            self.runs.apply(self.brain_key, launched['run_id'])
        self.assertIn('Owner edit.', self.skill.read_text(encoding='utf-8'))

    def test_spent_sealed_families_become_tuning_and_never_judge_again(self):
        seed_examples(self.brain)
        first = self.started_run('start-run-1')
        # Twelve families are now known and only four are fresh, too few to seal.
        with self.assertRaisesRegex(ValueError, 'examples_need_fresh_sealed'):
            self.begin_run('start-run-2')
        reason = self.runs.status(self.brain_key, SLUG)['examples']['reason']
        self.assertEqual(reason, 'examples_need_fresh_sealed')
        # Eight new families arrive next to the four untouched ones.
        seed_examples(self.brain, n=24)
        spent = R.consumed_families(self.runs._runs(self.brain_key), SLUG)
        self.assertEqual(spent, frozenset(first['sealed_families']))
        cases = R.load_cases(self.brain, SLUG, spent)
        self.assertTrue(all(case.split == 'tuning' for case in cases if case.family in spent))
        self.assertEqual(self.split_sizes(cases)[1], 12)
        third = self.started_run('start-run-3')
        self.assertFalse(third['sealed_reused'])
        self.assertFalse(set(third['sealed_families']) & spent)

    def test_orphaned_run_stops_blocking_and_cancel_is_recorded(self):
        seed_examples(self.brain)
        far_future = 10**10
        unspawned = self.runs_without_worker()
        # spawn does nothing, so this run never gets a worker.
        launched = unspawned.start(self.brain_key, SLUG, event_key='start-bg-1')
        run_id = launched['run_id']
        with self.assertRaisesRegex(ConflictError, 'busy'):
            unspawned.start(self.brain_key, SLUG, event_key='start-bg-2')
        self.assertEqual(unspawned.cancel(self.brain_key, run_id)['cancelling'], True)
        self.assertTrue(unspawned.get(self.brain_key, run_id)['cancel_requested'])
        # In the process that launched it, a long run is never timed out.
        unspawned.clock = lambda: far_future
        self.assertEqual(unspawned.get(self.brain_key, run_id)['state'], 'running')
        # A fresh instance owns no worker for it, so it is marked interrupted.
        after_restart = self.runs_without_worker(clock=lambda: far_future)
        self.assertEqual(after_restart.get(self.brain_key, run_id)['error'], 'interrupted')
        after_restart.start(self.brain_key, SLUG, event_key='start-bg-3')
        original_boot = R.BOOT_ID
        R.BOOT_ID = 'another-process'
        try:
            states = [run['state'] for run in unspawned._runs(self.brain_key)]
            self.assertTrue(all(state != 'running' for state in states))
        finally:
            R.BOOT_ID = original_boot

    def test_protected_skill_missing_examples_and_engine_down(self):
        self.protected.add(SLUG)
        seed_examples(self.brain)
        with self.assertRaisesRegex(PermissionError, 'skill_protected'):
            self.begin_run()
        self.protected.clear()
        self.brain.joinpath('skills', SLUG, 'examples.json').unlink()
        with self.assertRaisesRegex(ValueError, 'examples_missing'):
            self.begin_run()
        self.assertFalse(self.runs.status(self.brain_key, SLUG)['examples']['ok'])
        with self.assertRaisesRegex(ValueError, 'invalid_skill'):
            self.runs.status(self.brain_key, '../x')
        seed_examples(self.brain)

        def no_engine(brain):
            raise PermissionError('engine_unavailable: grok')

        with self.assertRaisesRegex(PermissionError, 'engine_unavailable'):
            offline = R.LoopRuns(self.tmp / 'state3', engines=no_engine, protected=never_protected)
            offline.start(self.brain_key, SLUG, event_key='start-down')

    def test_engine_dying_mid_run_fails_the_run_instead_of_judging_it(self):
        seed_examples(self.brain)

        def solver_breaks(brain):
            _, improve = engines(brain)

            def quota_exhausted(skill, prompt):
                raise ConnectionError('quota')

            return quota_exhausted, improve

        runs = R.LoopRuns(
            self.tmp / 'state4', engines=solver_breaks, protected=never_protected, spawn=run_inline
        )
        launched = runs.start(self.brain_key, SLUG, event_key='start-fail')
        run = runs.get(self.brain_key, launched['run_id'])
        self.assertEqual(run['state'], 'failed')
        self.assertTrue(run['error'].startswith('engine_unavailable'))

    def test_http_routes_start_read_cancel_and_apply(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import improvement_activation_api as API

        seed_examples(self.brain)
        app = FastAPI()
        deps = API.ActivationApiDeps(
            activations=lambda: None,
            resolve_brain=lambda value: str(self.brain),
            loop_runs=lambda: self.runs,
        )
        API.register(app, deps)
        client = TestClient(app)
        status = client.get('/improvement-loops?slug=doi-soat').json()
        self.assertEqual(status['examples']['estimated_calls'], 67)
        start_body = {'slug': SLUG, 'event_key': 'http-loop-start'}
        run_id = client.post('/improvement-loops', json=start_body).json()['run']['run_id']
        run_url = f'/improvement-loops/{run_id}'
        self.assertEqual(client.get(run_url).json()['run']['state'], 'done')
        cancelled = client.post(run_url + '/cancel', json={'event_key': 'http-loop-cancel'})
        self.assertEqual(cancelled.status_code, 409)
        applied = client.post(run_url + '/apply', json={'event_key': 'http-loop-apply'})
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertEqual(client.get('/improvement-loops/ilr_bad').status_code, 422)


if __name__ == '__main__':
    unittest.main()
