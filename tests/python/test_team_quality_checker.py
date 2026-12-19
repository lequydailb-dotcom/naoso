"""A command check that cannot run in isolation never earns a Quality job an automatic pass."""

from _paths import SERVER  # noqa: F401
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
import team_acceptance
import team_runner

CHECKER_COMMAND = {'kind': 'command_ok', 'command': 'python checker.py'}
TEAM = {'team_id': 'quality'}


def always_green(*args):
    return {'ran': True, 'exit': 0}


def quality_policy(enabled):
    return SimpleNamespace(policy=lambda tid: {'enabled': enabled})


def stub_runner(brain, quality_enabled):
    """A TeamRunner built without __init__, carrying just what _pin_checkers looks at."""
    stub = object.__new__(team_runner.TeamRunner)
    stub.brain_root = lambda team: brain
    stub.quality = quality_policy(quality_enabled)
    return stub


class QualityCheckerIsolation(unittest.TestCase):
    def test_checker_outside_isolation_is_stopped_before_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp)
            # checker.py imports something the worker is free to change, so a green run would
            # prove nothing at all.
            (brain / 'checker.py').write_text('import mutable_fixture', encoding='utf-8')
            stub = stub_runner(brain, quality_enabled=True)
            criterion = stub._pin_checkers(TEAM, [CHECKER_COMMAND])[0]

            runs_seen = []

            def recording_run(*args):
                runs_seen.append(args)
                return always_green()

            verdict, evidence = team_acceptance.check_one(criterion, brain, recording_run)
            self.assertEqual('unknown', verdict)
            self.assertEqual('checker_isolation_unavailable', evidence.get('reason'))
            self.assertFalse(runs_seen, 'mutable imports/fixtures cannot produce a trusted pass')

            # Switching Quality off afterwards keeps the flag on a criterion pinned earlier.
            stub.quality = quality_policy(False)
            pinned_again = stub._pin_checkers(TEAM, [criterion])[0]
            self.assertTrue(pinned_again['requires_isolated_checker'])

    def test_ordinary_command_passes_when_quality_is_off(self):
        echo_check = {'kind': 'command_ok', 'command': 'echo ok'}
        with tempfile.TemporaryDirectory() as tmp:
            verdict, _ = team_acceptance.check_one(echo_check, Path(tmp), always_green)
            self.assertEqual('pass', verdict)


if __name__ == '__main__':
    unittest.main()
