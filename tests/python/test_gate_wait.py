"""Gate timing: one call's wait for Naota, and the patience advised to the outside AI.

Run offline with: python tests/run.py gate_wait

Background: ChatGPT gave up after roughly ten minutes, leaving the owner to ask it by hand to
"check Naota results". So a single call now waits 45 s instead of 25 (fewer round trips during a
long job) and the advice grew from 10 to 20 minutes. A single call must still finish inside the
~60 s that many MCP HTTP clients tolerate.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-gate-wait-'))

import chat_bridge as bridge  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    if passed:
        print('ok   ' + label)
        return
    print('FAIL ' + label + (f'  [{detail}]' if detail else ''))
    failed_checks.append(label)


def tool_text():
    """Description plus schema of every bridge tool, as one string to search in."""
    pieces = [
        str(tool.get('description', '')) + str(tool.get('schema', ''))
        for tool in bridge.TOOLS.values()
    ]
    return ' '.join(pieces)


default_wait = bridge.DEFAULT_WAIT_S
ceiling = bridge.MAX_WAIT_S
advised = bridge.ADVISED_WAIT_S

check('a single call waits 45 s unless told otherwise', default_wait == 45, default_wait)
check('the default wait is within the ceiling', default_wait <= ceiling)
check('the ceiling is below the ~60 s an MCP client allows', ceiling < 60, ceiling)
check('the outside AI is advised to hold on for 20 minutes', advised == 1200, advised)

text = tool_text()
check('tool descriptions mention the new figures', 'default 45' in text and '20 minutes' in text)

print()
if failed_checks:
    print(f'{len(failed_checks)} FAILED')
    raise SystemExit(1)
print('all ok')
