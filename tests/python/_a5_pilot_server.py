"""Launcher for the A5 pilot server, started by test_resonance_a5_pilot.py.

It serves this checkout's unmodified `main.app`. The only thing swapped is the background-job
engine factory `main._resonance_engine`, which gets wrapped by the pilot's per-role call ledger
from `_a5_pilot_ledger.py`. No product code or other flow is touched.

    python tests/python/_a5_pilot_server.py

The runner provides the environment, and nothing defaults to "model calls allowed":
- NAOTA_A5_PILOT_MODE is `dry` or `real`; anything else (or nothing) and the server will not start.
- NAOTA_A5_PILOT_LEDGER names the per-role ledger JSON, which the runner has already created.
- NAOTA_A5_PILOT_CAPS is JSON like {"maker": n, "reviewer": n}: the ceiling for the current phase,
  counted cumulatively in the ledger. Roles not listed (the goal planner, any other system prompt)
  get a ceiling of 0.
- NAOTA_A5_PILOT_SCRIPT, dry mode only: JSON {"work": [...], "review": [...]} for the fake engine.

How a call ends is decided by the host's own error rules (`_a5_pilot_ledger.Counted`). A second
wrapper sits on `GoalDeps._ask`, so that when the host itself rules the call an error after the
engine ran, the ledger row is lowered as well.

When the ledger refuses a call (ledger closed or cap reached) the factory returns (None, reason)
and never builds an engine. The host treats that as "engine unavailable" and ends the turn through
A5's not-run path.

In dry mode the real factory is a trap: reaching it records a `tripwire` event and yields no
engine. The fake engine only replays the script and the dry settings name a provider that does not
exist, so no route leads to a real model.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parent.parent
SERVER_DIR = REPO_ROOT / 'server'
RUN_MODE = os.environ.get('NAOTA_A5_PILOT_MODE', '')
LEDGER_PATH = os.environ.get('NAOTA_A5_PILOT_LEDGER', '')

ledger_ready = bool(LEDGER_PATH) and Path(LEDGER_PATH).is_file()
if RUN_MODE not in ('dry', 'real') or not ledger_ready:
    print('[a5-pilot] từ chối khởi động: thiếu NAOTA_A5_PILOT_MODE hay sổ lượt', file=sys.stderr)
    sys.exit(3)
CALL_CAPS = json.loads(os.environ.get('NAOTA_A5_PILOT_CAPS') or '{}')
DRY = RUN_MODE == 'dry'

if DRY:
    # The judge engine and the team learning turn would get around the tripwire, so a dry run
    # switches them off as well. These must be in place before main is imported.
    os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
    os.environ['NAOTA_NO_REAL_REVIEW_ENGINE'] = '1'
    os.environ['NAOTA_NO_REAL_TEAM_ENGINE'] = '1'

sys.path.insert(0, str(THIS_DIR))
sys.path.insert(0, str(SERVER_DIR))
os.chdir(str(SERVER_DIR))
import _a5_pilot_ledger as ledger_mod  # noqa: E402
import main  # noqa: E402
import resonance as resonance_mod  # noqa: E402

role_ledger = ledger_mod.RoleLedger(LEDGER_PATH, CALL_CAPS)


def role_of(sys_prompt: str) -> str:
    """Ledger role for a system prompt: the reviewer, the maker, or anything else."""
    roles = {resonance_mod.REVIEW_SYSTEM: 'reviewer', resonance_mod.SYSTEM_PROMPT: 'maker'}
    return roles.get(sys_prompt, 'other')


def _next_scripted_step(script_file: Path, role: str):
    """Pop the next step for `role` from the dry script; the last step is kept and repeats."""
    try:
        script = json.loads(script_file.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        script = {}
    lane = 'review' if role == 'reviewer' else 'work'
    steps = script.get(lane) or []
    if not steps:
        return {'error': 'kịch bản dry trống'}
    if len(steps) > 1:
        script[lane] = steps[1:]
        script_file.write_text(json.dumps(script, ensure_ascii=False), encoding='utf-8')
    return steps[0]


def _install_dry_factory():
    script_file = Path(os.environ.get('NAOTA_A5_PILOT_SCRIPT', ''))

    def tripwire_factory(sys_prompt, tag='resonance'):
        # Only the forced-real dry case gets here: note the attempt and hand back no engine.
        role_ledger.tripwire(role_of(sys_prompt))
        return None, {'blocked': 'dry_tripwire'}

    class ScriptedEngine:
        def __init__(self, role):
            self.role = role
            self.max_wall_s = None

        def is_available(self):
            return True

        async def query(self, prompt):
            step = _next_scripted_step(script_file, self.role)
            spec = step if isinstance(step, dict) else {}
            if spec.get('sleep'):
                # Pretend to hang past the time limit of the background phase.
                await asyncio.sleep(float(spec['sleep']))
            elif spec.get('events'):
                for frame in spec['events']:
                    yield frame
            elif spec.get('error'):
                yield {'type': 'error', 'content': spec['error']}
            else:
                yield {'type': 'final', 'content': step, 'tokens_in': 1, 'tokens_out': 1}

    def scripted_factory(sys_prompt, tag='resonance'):
        if os.environ.get('NAOTA_A5_PILOT_DRY_FORCE_REAL') == '1':
            return tripwire_factory(sys_prompt, tag)
        settings = {'provider': 'pilot-dry', 'model': 'fake', 'text_only': True}
        return ScriptedEngine(role_of(sys_prompt)), settings

    return scripted_factory


engine_factory = _install_dry_factory() if DRY else main._resonance_engine
main._resonance_engine = ledger_mod.wrap_factory(engine_factory, role_ledger, role_of)

# The host's own verdict on the call it just made: an error there lowers the ledger row too.
resonance_mod.GoalDeps._ask = ledger_mod.wrap_ask(resonance_mod.GoalDeps._ask, role_ledger)

print(f'[a5-pilot] mode={RUN_MODE} caps={CALL_CAPS} sổ đã gắn', file=sys.stderr)

import uvicorn  # noqa: E402

port = int(os.environ.get('NAOTA_PORT', '7793'))
uvicorn.run(main.app, host='127.0.0.1', port=port, reload=False)
