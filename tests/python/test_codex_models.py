"""The ChatGPT model list in Naota comes live from the Codex app-server, not a fixed list.

    python tests/run.py codex_models

No real Codex process is started and the network is never touched.
"""

import _paths  # noqa: F401
import json
import sys

import codex_models as cm  # noqa: E402


_fails = []

# Codex's answer to model/list: an older model, a hidden one, the default, and a duplicate.
MODEL_LIST_PAGE = {
    'data': [
        {'id': 'gpt-old', 'displayName': 'Old', 'hidden': False, 'isDefault': False},
        {'id': 'gpt-hidden', 'hidden': True, 'isDefault': False},
        {
            'id': 'gpt-new',
            'displayName': 'New',
            'hidden': False,
            'isDefault': True,
            'defaultReasoningEffort': 'low',
            'supportedReasoningEfforts': [
                {'reasoningEffort': 'low'},
                {'reasoningEffort': 'max'},
            ],
        },
        {'id': 'gpt-new', 'hidden': False},
    ],
    'nextCursor': None,
}
HAPPY_REPLIES = [
    {'id': 0, 'result': {'userAgent': 'Codex/test'}},
    {'method': 'notice', 'params': {}},
    {'id': 1, 'result': MODEL_LIST_PAGE},
]


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


class _RecordingStdin:
    def __init__(self) -> None:
        self.lines = []

    def write(self, value) -> None:
        self.lines.append(value)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


class _ScriptedStdout:
    def __init__(self, replies) -> None:
        self._pending = iter(json.dumps(reply) + '\n' for reply in replies)

    def readline(self):
        return next(self._pending, '')


class _FakeAppServer:
    """Enough of subprocess.Popen for codex_models: pipes plus process control."""

    def __init__(self, replies) -> None:
        self.stdin = _RecordingStdin()
        self.stdout = _ScriptedStdout(replies)
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


launch = {}


def _launch_happy_server(argv, **kwargs):
    launch['argv'] = argv
    launch['kwargs'] = kwargs
    launch['proc'] = _FakeAppServer(HAPPY_REPLIES)
    return launch['proc']


listing = cm.list_models(timeout=2, cli_path='codex-test', popen_factory=_launch_happy_server)
check('spawn đúng app-server', launch['argv'] == ['codex-test', 'app-server'])
check('default live được đưa lên đầu', listing['models'] == ['gpt-new', 'gpt-old'])
check('không lộ model hidden hoặc trùng', 'gpt-hidden' not in listing['models'])
check(
    'giữ metadata effort từ Codex',
    listing['items'][0]['supported_reasoning_efforts'] == ['low', 'max'],
)
check(
    'trả nguồn và default rõ ràng',
    listing['source'] == 'codex-app-server' and listing['default_model'] == 'gpt-new',
)

requests = [json.loads(line) for line in launch['proc'].stdin.lines]
check(
    'handshake initialize trước model/list',
    [request.get('method') for request in requests] == ['initialize', 'initialized', 'model/list'],
)
list_params = requests[-1]['params']
check(
    'picker chỉ hỏi model đang hiển thị',
    list_params['includeHidden'] is False and list_params['limit'] == 100,
)
check('subprocess luôn được dừng', launch['proc'].returncode == 0)

# An old or broken CLI rejects initialize; the caller then falls back to its own list.
refusing_server = _FakeAppServer([{'id': 0, 'error': {'message': 'old CLI'}}])
fallback = cm.list_models(
    timeout=2,
    cli_path='codex-test',
    popen_factory=lambda *args, **kwargs: refusing_server,
)
check('CLI cũ/lỗi trả None để caller fallback', fallback is None)

print()
if _fails:
    print(f'{len(_fails)} test HỎNG: ' + ', '.join(_fails))
    sys.exit(1)
print('Tất cả test codex_models đã qua.')
