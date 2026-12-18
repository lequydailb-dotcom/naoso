"""The CI `on:` block: all three triggers are present, and none may quietly disappear.

These three lines are not decoration; each one closes a DIFFERENT gap:

- `push` listening on `claude/**`: a Claude Code session always pushes its
  commits to the branch BEFORE it opens the PR. At push time there is no PR yet,
  so `pull_request` does not fire, and opening the PR afterwards sometimes does
  not start a run for commits that were already there. Without this line someone
  has to go to the Actions tab and start CI by hand each time, and a run really
  was missed once (0.49.x).
- `pull_request`: a PR from a fork never produces a `push` event in the main
  repo. With more than 100 forks, dropping it would shut CI off for every outside
  contribution, which are the PRs that most need checking.
- `workflow_dispatch`: the way to rerun an old commit without pushing a junk one.

No third-party YAML parser here (CI installs only requirements.txt and pytest);
reading the raw `on:` block is enough to catch an accidental deletion.
"""

import re  # noqa: E402
from _paths import ROOT  # noqa: E402,F401

CI_YML = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8')

fails = []


def check(name: str, condition: bool) -> None:
    print(('PASS: ' if condition else 'FAIL: ') + name)
    if not condition:
        fails.append(name)


def has_key_line(text, key):
    return re.search(rf'^\s*{key}:\s*$', text, re.M) is not None


# Take only the `on:` block (from the `on:` line up to `jobs:`) and drop comment
# lines. Searching the whole file would let a word inside a comment turn the test
# green by accident, which is exactly how a canary becomes useless.
raw_on_block = CI_YML.split('\non:', 1)[1].split('\njobs:', 1)[0]
ON = '\n'.join(line for line in raw_on_block.splitlines() if not line.strip().startswith('#'))

check('listens to push', has_key_line(ON, 'push'))
branches_line = re.search(r'^\s*branches:\s*\[(.*?)\]\s*$', ON, re.M)
push_branches = (
    [branch.strip().strip('\'"') for branch in branches_line.group(1).split(',')]
    if branches_line
    else []
)
check('push still listens on main', 'main' in push_branches)
# The main canary of this file. It is the newest line and the one most likely to
# be "cleaned up" later, since at a glance it looks like a leftover branch from
# an old session.
check(
    'CANARY: push listens on claude/** (without it CI must be started by hand)',
    'claude/**' in push_branches,
)
check(
    'pull_request is still there (the only way in for fork PRs)',
    has_key_line(ON, 'pull_request'),
)
check(
    'workflow_dispatch is still there (the way to rerun an old commit)',
    has_key_line(ON, 'workflow_dispatch'),
)
# The reasons for these lines live in comments right beside them. Without those
# comments a later reader sees three bare lines and is tempted to trim them.
check(
    'the reason for listening on claude/** is written in the file',
    'claude/**' in CI_YML and 'chưa có PR' in CI_YML,
)
check('the reason pull_request must stay is written in the file', 'fork' in CI_YML)

if fails:
    raise SystemExit(f'\nFAIL - test_ci_trigger: {len(fails)} lỗi')
print('\nOK - test_ci_trigger: tất cả pass')
