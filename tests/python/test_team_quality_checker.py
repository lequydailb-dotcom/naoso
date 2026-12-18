"""A Quality job cannot be passed automatically by a command that runs outside isolation."""

from _paths import SERVER  # noqa: F401
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
import team_acceptance
import team_runner


def runner_for(brain_folder, quality_on):
    """A bare TeamRunner with only the two attributes _pin_checkers reads."""
    team_runner_obj = object.__new__(team_runner.TeamRunner)
    team_runner_obj.brain_root = lambda team: brain_folder
    team_runner_obj.quality = SimpleNamespace(policy=lambda tid: {'enabled': quality_on})
    return team_runner_obj


COMMAND_CRITERION = {'kind': 'command_ok', 'command': 'python checker.py'}


class CheckerIsolation(unittest.TestCase):
    def test_unisolated_checker_is_blocked_before_it_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            brain_folder = Path(tmp)
            # The checker imports a file the worker can edit, so its pass proves nothing.
            (brain_folder / 'checker.py').write_text('import mutable_fixture', encoding='utf-8')
            pinner = runner_for(brain_folder, quality_on=True)
            pinned = pinner._pin_checkers({'team_id': 'quality'}, [COMMAND_CRITERION])[0]

            executed = []

            def fake_execute(*args):
                executed.append(args)
                return {'ran': True, 'exit': 0}

            verdict, evidence = team_acceptance.check_one(pinned, brain_folder, fake_execute)
            self.assertEqual('unknown', verdict)
            self.assertEqual('checker_isolation_unavailable', evidence.get('reason'))
            self.assertFalse(executed, 'mutable imports/fixtures cannot produce a trusted pass')

            # Turning Quality off later must not strip the flag from an already pinned criterion.
            pinner.quality = SimpleNamespace(policy=lambda tid: {'enabled': False})
            repinned = pinner._pin_checkers({'team_id': 'quality'}, [pinned])[0]
            self.assertTrue(repinned['requires_isolated_checker'])

    def test_plain_command_without_quality_still_passes(self):
        legacy = {'kind': 'command_ok', 'command': 'echo ok'}
        with tempfile.TemporaryDirectory() as tmp:
            verdict, _ = team_acceptance.check_one(
                legacy, Path(tmp), lambda *args: {'ran': True, 'exit': 0}
            )
            self.assertEqual('pass', verdict)


if __name__ == '__main__':
    unittest.main()
