"""The fake Schedule registry is gone for good, and the real sources of the Tasks page survive.

Run by hand or in CI:

    python tests/run.py jobs

Why this exists: automations.json never had anything executing it. The scheduler loop in main.py
had no branch that read it, and none of the four brains even had the file. Phase 1 deleted it
without adding a replacement endpoint, because the Tasks page already reads /loops and
/reminders directly.

What is pinned here:
- every /automations* route is absent from the app;
- the three registry helpers and the two projection layers are deleted (the only caller of all
  five was GET /automations);
- the capability map no longer has an 'automations' key, and both _gather_capabilities and
  _render_naota_index still run (a helper deleted while a call to it survives would raise
  NameError inside rebuild_naota_index on every scheduler tick);
- the real endpoints the Tasks page depends on are still alive;
- /automations/sync is deleted: it wrote into the very registry that was removed, and it was
  the least guarded engine call in the codebase.
"""

from _paths import ROOT, SERVER, moi_duong_dan  # noqa: E402,F401  - puts server/ on sys.path
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-jobstest-'))

import main  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok  ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


def gone_from_main(attr_name):
    return not hasattr(main, attr_name)


main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
# Walk nested routers too. Since fastapi 0.141 a plain read of app.routes misses the endpoints
# mounted through sub-routers, which would make every "route is gone" check below pass falsely.
route_paths = moi_duong_dan(main.app)

# 1. No Schedule route is left.
check(
    'route: every /automations* path is gone',
    not any(path.startswith('/automations') for path in route_paths),
)

# 2. Nothing can write automations.json any more.
for helper in ('_read_automations', '_write_automations', '_automations_path'):
    check(f'helper: {helper} is gone', gone_from_main(helper))
# Match the exact path expression, not the bare file name: unrelated comments in main.py (one
# about atomic writes, one explaining this very removal) still mention "automations.json", so a
# bare match could never pass even with correct code.
check(
    'source: no code builds a path to automations.json',
    '"Naota" / "automations.json"' not in main_source,
)

# 2b. The two layers that dressed loops and reminders up as Schedule rows went with it. They
# invented a schedule string at GET time, and GET /automations was their only caller.
check('projection: _loops_as_routines is gone', gone_from_main('_loops_as_routines'))
check(
    'projection: pending_as_automations is gone',
    not hasattr(main.reminders_feature, 'pending_as_automations'),
)

# 3. The capability map is clean AND still builds. This is the most important part: a leftover
# call to a deleted helper would crash rebuild_naota_index on every scheduler tick.
capabilities = main._gather_capabilities('brain')
check("caps: no 'automations' key", 'automations' not in capabilities)
check('caps: _gather_capabilities still runs (no NameError)', isinstance(capabilities, dict))
check(
    'caps: _render_naota_index still runs',
    isinstance(main._render_naota_index(capabilities), str),
)
check(
    "caps: the index has no 'Lịch (automations)' section",
    'Lịch (automations)' not in main._render_naota_index(capabilities),
)

# 4. The real sources must survive. If the removal took one of these with it the Tasks page
# would go blank, and catching it here is far cheaper than waiting for a UI test.
for path, purpose in (
    ('/loops', 'the Tasks page reads loops here'),
    ('/reminders', 'the Tasks page reads reminders here'),
    ('/reminders/cancel', 'the Cancel reminder button'),
):
    check(f'route: {path} still exists ({purpose})', path in route_paths)

# 5. The sync route ran the engine with tag="routines" and no allowed_tools, which meant
# bypassPermissions plus loaded setting sources; its "only list" rule lived only in the prompt.
check('sync: /automations/sync route is gone', '/automations/sync' not in route_paths)
check("sync: no engine call with tag='routines'", 'tag="routines"' not in main_source)
check('sync: no RemoteTrigger list prompt', 'RemoteTrigger' not in main_source)


if failed_checks:
    print(f'\nFAIL - test_jobs: {len(failed_checks)} failed: {failed_checks}')
    sys.exit(1)
print('\nOK - test_jobs: all pass')
