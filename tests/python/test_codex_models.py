"""Naota reads the ChatGPT model list from the Codex app-server while running, not from a table.

    python tests/run.py codex_models

The app-server is a stand-in object: no Codex process starts and nothing goes on the network.
"""

import _paths  # noqa: F401
import io
import json
import sys

import codex_models as cm  # noqa: E402

failures = []

NEW_MODEL = {
    'id': 'gpt-new',
    'displayName': 'New',
    'hidden': False,
    'isDefault': True,
    'defaultReasoningEffort': 'low',
    'supportedReasoningEfforts': [{'reasoningEffort': effort} for effort in ('low', 'max')],
}
# What Codex answers to model/list here: an old model, a hidden one, the default one, and the
# default again as a duplicate.
MODEL_PAGE = {
    'data': [
        {'id': 'gpt-old', 'displayName': 'Old', 'hidden': False, 'isDefault': False},
        {'id': 'gpt-hidden', 'hidden': True, 'isDefault': False},
        NEW_MODEL,
        {'id': 'gpt-new', 'hidden': False},
    ],
    'nextCursor': None,
}
GOOD_SESSION = (
    {'id': 0, 'result': {'userAgent': 'Codex/test'}},
    {'method': 'notice', 'params': {}},
    {'id': 1, 'result': MODEL_PAGE},
)


def check(label, passed) -> None:
    print(f'{"ok   " if passed else "FAIL "}{label}')
    if not passed:
        failures.append(label)


class KeptStdin(io.StringIO):
    """A stdin pipe that still lets the test read what was written after the code closes it."""

    def close(self) -> None:
        return None


class StandInAppServer:
    """The parts of subprocess.Popen that codex_models touches: two pipes and the exit status."""

    def __init__(self, replies) -> None:
        self.stdin = KeptStdin()
        self.stdout = io.StringIO(''.join(json.dumps(reply) + '\n' for reply in replies))
        self.returncode = None

    def sent_requests(self):
        return [json.loads(line) for line in self.stdin.getvalue().splitlines()]

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def kill(self) -> None:
        self.returncode = -9


class Launcher:
    """popen_factory that remembers how it was called and hands back one stand-in server."""

    def __init__(self, server) -> None:
        self.server = server
        self.argv = None

    def __call__(self, argv, **kwargs):
        self.argv = argv
        return self.server


launcher = Launcher(StandInAppServer(GOOD_SESSION))
result = cm.list_models(timeout=2, cli_path='codex-test', popen_factory=launcher)
check('the app-server subcommand is the one started', launcher.argv == ['codex-test', 'app-server'])
check('the live default model comes first', result['models'] == ['gpt-new', 'gpt-old'])
check('hidden and repeated models are left out', 'gpt-hidden' not in result['models'])
check(
    'reasoning effort details from Codex are kept',
    result['items'][0]['supported_reasoning_efforts'] == ['low', 'max'],
)
check(
    'source and default model are reported',
    result['source'] == 'codex-app-server' and result['default_model'] == 'gpt-new',
)

requests = launcher.server.sent_requests()
check(
    'initialize happens before model/list',
    [request.get('method') for request in requests] == ['initialize', 'initialized', 'model/list'],
)
query = requests[-1]['params']
check(
    'the picker asks only for visible models',
    query['includeHidden'] is False and query['limit'] == 100,
)
check('the process is always stopped afterwards', launcher.server.returncode == 0)

# An outdated or broken CLI turns initialize down; then the caller uses its own list instead.
refusal = StandInAppServer([{'id': 0, 'error': {'message': 'old CLI'}}])
check(
    'an old or broken CLI gives None so the caller can fall back',
    cm.list_models(timeout=2, cli_path='codex-test', popen_factory=Launcher(refusal)) is None,
)

print()
if failures:
    print(f'{len(failures)} test HỎNG: ' + ', '.join(failures))
    sys.exit(1)
print('Tất cả test codex_models đã qua.')
