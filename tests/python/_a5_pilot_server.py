"""Server process for the A5 pilot: the checkout's real `main.app`, with only the background-job engine
factory `main._resonance_engine` wrapped by the pilot's per-role call ledger
(`_a5_pilot_ledger.py`). No product code and no other flow changes.

    python tests/python/_a5_pilot_server.py   # started by test_resonance_a5_pilot.py

Environment (set by the runner; no default allows a model call):
- NAOTA_A5_PILOT_MODE: `dry` or `real`. Missing or unknown: refuse to start.
- NAOTA_A5_PILOT_LEDGER: the per-role ledger (JSON). MUST exist (the runner creates it once).
- NAOTA_A5_PILOT_CAPS: JSON {"maker": n, "reviewer": n}, the ceiling of THIS phase (counted
  cumulatively in the ledger). Any other role (goal planner, every other system prompt) is 0.
- NAOTA_A5_PILOT_SCRIPT (dry only): JSON {"work": [...], "review": [...]} for the fake engine.

Each call's outcome follows the host's error rules (see `_a5_pilot_ledger.Counted`). A second
wrapper around `GoalDeps._ask` lets the host's own final verdict (an error after the engine was
called) lower the ledger row too.

A blocked call (ledger closed, cap reached): the factory returns (None, reason) without touching
a real engine; the host reads that as "engine could not be built" and returns the turn through
A5's not-run path.

dry: the "real" factory is a TRAP (touching it logs a `tripwire` event and returns None), the fake
engine only reads the script, and the dry settings use a provider that does not exist. No path
leads to a real engine."""

import asyncio
import json
import os
import sys
from pathlib import Path

THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parent.parent
RUN_MODE = os.environ.get('NAOTA_A5_PILOT_MODE', '')
LEDGER_PATH = os.environ.get('NAOTA_A5_PILOT_LEDGER', '')
if RUN_MODE not in ('dry', 'real') or not LEDGER_PATH or not Path(LEDGER_PATH).is_file():
    print('[a5-pilot] từ chối khởi động: thiếu NAOTA_A5_PILOT_MODE hay sổ lượt', file=sys.stderr)
    sys.exit(3)
CALL_CAPS = json.loads(os.environ.get('NAOTA_A5_PILOT_CAPS') or '{}')
if RUN_MODE == 'dry':
    # Dry mode must never touch a real model: also disable the judge engine and the team learning
    # turn, which would otherwise slip past the tripwire. This has to be set before main is imported.
    os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
    os.environ['NAOTA_NO_REAL_REVIEW_ENGINE'] = '1'
    os.environ['NAOTA_NO_REAL_TEAM_ENGINE'] = '1'

sys.path.insert(0, str(THIS_DIR))
sys.path.insert(0, str(REPO_ROOT / 'server'))
os.chdir(str(REPO_ROOT / 'server'))
import _a5_pilot_ledger as ledger_mod  # noqa: E402
import main  # noqa: E402
import resonance as resonance_mod  # noqa: E402

role_ledger = ledger_mod.RoleLedger(LEDGER_PATH, CALL_CAPS)


def role_of(sys_prompt: str) -> str:
    if sys_prompt == resonance_mod.REVIEW_SYSTEM:
        return 'reviewer'
    if sys_prompt == resonance_mod.SYSTEM_PROMPT:
        return 'maker'
    return 'other'


if RUN_MODE == 'dry':
    SCRIPT_PATH = Path(os.environ.get('NAOTA_A5_PILOT_SCRIPT', ''))

    # Reached only through the real path in the dry-tripwire case; touching it is logged and blocked.
    def _trap(sys_prompt, tag='resonance'):
        role_ledger.tripwire(role_of(sys_prompt))
        return None, {'blocked': 'dry_tripwire'}

    class _FakeEngine:
        def __init__(self, role):
            self.role, self.max_wall_s = role, None

        def is_available(self):
            return True

        async def query(self, prompt):
            try:
                script_data = json.loads(SCRIPT_PATH.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                script_data = {}
            script_key = 'review' if self.role == 'reviewer' else 'work'
            queue = script_data.get(script_key) or []
            step = queue[0] if queue else {'error': 'kịch bản dry trống'}
            if len(queue) > 1:
                script_data[script_key] = queue[1:]
                SCRIPT_PATH.write_text(
                    json.dumps(script_data, ensure_ascii=False), encoding='utf-8'
                )
            # A sleep step simulates an engine that hangs longer than the background phase time limit.
            if isinstance(step, dict) and step.get('sleep'):
                await asyncio.sleep(float(step['sleep']))
                return
            if isinstance(step, dict) and step.get('events'):
                for frame in step['events']:
                    yield frame
                return
            if isinstance(step, dict) and step.get('error'):
                yield {'type': 'error', 'content': step['error']}
                return
            yield {'type': 'final', 'content': step, 'tokens_in': 1, 'tokens_out': 1}

    def _make_fake_engine(sys_prompt, tag='resonance'):
        if os.environ.get('NAOTA_A5_PILOT_DRY_FORCE_REAL') == '1':
            return _trap(sys_prompt, tag)
        return _FakeEngine(role_of(sys_prompt)), {
            'provider': 'pilot-dry',
            'model': 'fake',
            'text_only': True,
        }

    main._resonance_engine = ledger_mod.wrap_factory(_make_fake_engine, role_ledger, role_of)
else:
    main._resonance_engine = ledger_mod.wrap_factory(main._resonance_engine, role_ledger, role_of)

# Second layer: the host's final verdict for the call that was just built. When the host reports
# an error, the ledger row is downgraded too.
resonance_mod.GoalDeps._ask = ledger_mod.wrap_ask(resonance_mod.GoalDeps._ask, role_ledger)

print(f'[a5-pilot] mode={RUN_MODE} caps={CALL_CAPS} sổ đã gắn', file=sys.stderr)

import uvicorn  # noqa: E402

uvicorn.run(
    main.app, host='127.0.0.1', port=int(os.environ.get('NAOTA_PORT', '7793')), reload=False
)
