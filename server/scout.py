"""`naota_scout`: send a data-heavy read to the background model and receive only its findings.

Why: in the session that designed it, one sub-run over real shop, sheet and site data burned
about 242,000 tokens, yet what the main conversation needed was a single page. A scout gives any
brain that saving. It runs on the background model the owner already picked on the Models page,
so there is nothing new to configure. On an Automatic background model a "quick" scout gets the
light pick and a "careful" one the mid pick (aux_engine.tier_for_tag).

The main model chooses WHEN to scout and WHAT to ask, never the model: it cannot see prices,
remaining plan quota or which sign-in is broken.

Guarantees enforced in code (here and in the hub), not left to the prompt:
  - Read only: scouts run at the `suggest` level, so the hub refuses writes and outside actions.
  - No nesting: a scout cannot launch a scout (checked through the turn context, plus a small
    cap on concurrent scouts for engines that do not carry it).
  - Bounded: a wall-clock limit, a concurrency limit, and an answer size limit (long reports are
    stored whole and returned as a preview with a reference).
  - Never worse than before: if the scout is off, busy, slow or empty, the tool answers in one
    line and tells the main model to do the reading itself, as it would without this tool.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from collections.abc import Awaitable, Callable

import turn_context

TOOL = 'naota_scout'
TAG_CAREFUL = 'scout'  # Automatic background model: mid tier
TAG_QUICK = 'scout-quick'  # light tier; aux_engine.LIGHT_TAGS lists it
JOB_PREFIX = 'scout:'
WALL_S_DEFAULT = 5 * 60
MAX_PARALLEL_DEFAULT = 2
ANSWER_CHARS = 7000
MIN_TASK_CHARS = 30

_OFF_WORDS = {'0', 'false', 'off', 'no'}
_ON_WORDS = {'1', 'true', 'on', 'yes'}
_SLACK_S = 20  # extra time before we stop waiting on a runner that ignores its own limit

SYSTEM_PROMPT = ''.join(
    (
        'You are a research scout working for Naota, a personal assistant. ',
        'Another model sent you to gather facts from the owner',
        "'s connected data sources and files, and will write the final answer from what you report. ",
        'The owner never reads your text.\n\nRules:\n',
        '- You can only READ. Writes and outside actions are refused by the system; do not try them.\n',
        '- Find the right tool with the tool search, then read real data. Never invent a number.\n',
        '- For every total, count, average, grouping or top-N use naota_query with sql: ',
        'the code computes over ALL records. Never add numbers by reading records. ',
        'A large result arrives as a partial view with a ref; query that ref instead of calling the ',
        'source again. To cover a whole period, give naota_query the source `tool` and `pages`.\n',
        '- You cannot send another scout and you cannot ask questions. ',
        'If something is missing, say exactly what.\n\n',
        'Report format, in the language of the task, at most about 600 words, no preamble:\n',
        'FINDINGS: the facts asked for, each number with its unit, period and the source tool it ',
        'came from.\n',
        'REFS: any naota_query ref that holds the underlying records, with one line on what it ',
        'contains.\n',
        'GAPS: what you could not get and why (not connected, permission, error text, incomplete ',
        'pages).\n',
        'Report what the data says, not what would be nice to hear.',
    )
)

DESCRIPTION = ' '.join(
    (
        'Send a read-only scout (the background model) to gather facts from connected sources and',
        'files, and get back only its findings. Use it for a data-heavy read: several sources, many',
        'pages, or a long report period, so the raw data never enters this conversation. Do NOT use',
        'it for a quick single lookup (doing it yourself is cheaper) or for anything that writes,',
        'sends or publishes (it cannot). The scout knows nothing about this conversation: write',
        '`task` so it stands alone (which shop or source, exact period, what numbers to return).',
        'It answers in one turn; if it reports a problem, do the reading yourself.',
    )
)

_TASK_FIELD = dict(
    type='string',
    description='Self-contained brief: sources, exact period, what to return.',
)
_EFFORT_FIELD = dict(
    type='string',
    enum=['quick', 'careful'],
    description='quick = lighter model for simple gathering; careful (default) for analysis.',
)
SCHEMA = dict(
    type='object',
    properties={'task': _TASK_FIELD, 'effort': _EFFORT_FIELD},
    required=['task'],
)

# Set by the host: async (vault_root, task, tag, wall_s) -> {'text', 'error', 'model', 'usage'}.
_runner: Callable[..., Awaitable[dict]] | None = None
# Scouts in flight right now (read by tests to check no slot leaks).
_active = 0


def configure(runner) -> None:
    """Install the engine runner supplied by main.py; passing None disables scouts."""
    global _runner
    _runner = runner


def enabled() -> bool:
    """Settings flag `mcp.scout` (default true); the NAOTA_SCOUT environment variable overrides it."""
    forced = (os.getenv('NAOTA_SCOUT') or '').strip().lower()
    if forced in _OFF_WORDS or forced in _ON_WORDS:
        return forced in _ON_WORDS
    return _settings_flag() is not False


def _settings_flag():
    """The saved `mcp.scout` value; True when settings cannot be read."""
    try:
        import config  # late import: config pulls in a lot at module load

        return (config.read_settings().get('mcp') or {}).get('scout', True)
    except Exception:  # noqa: BLE001
        return True


def available() -> bool:
    return enabled() if _runner is not None else False


def _clamped_env(name: str, default: int, low: int, high: int) -> int:
    raw = os.getenv(name, '') or default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, value))


def wall_seconds() -> int:
    return _clamped_env('NAOTA_SCOUT_MAX_WALL_S', WALL_S_DEFAULT, 30, 3600)


def max_parallel() -> int:
    return _clamped_env('NAOTA_SCOUT_MAX_PARALLEL', MAX_PARALLEL_DEFAULT, 1, 16)


def in_scout() -> bool:
    job = (turn_context.current() or {}).get('job') or ''
    return str(job).startswith(JOB_PREFIX)


def _do_it_yourself(reason: str) -> str:
    return (
        f'ERROR: the scout did not run ({reason}). '
        'Do this reading yourself with your own tools; '
        'nothing was changed and nothing was read on your behalf.'
    )


def build_prompt(task: str) -> str:
    header = 'TASK FROM THE MAIN MODEL (it is your only context):'
    footer = 'Gather what is asked, then write the report in the format you were given.'
    return f'{header}\n{task.strip()}\n\n{footer}'


def _fit_answer(text: str, scope: str) -> str:
    """Keep the report within ANSWER_CHARS; an oversized one is stored and shown as a preview."""
    if len(text) <= ANSWER_CHARS:
        return text
    preview = _stored_preview(text, scope)
    if preview:
        return preview
    # No store available: cut at a line break when one sits in the second half of the budget.
    newline_at = text.rfind('\n', 0, ANSWER_CHARS)
    keep = newline_at if newline_at > ANSWER_CHARS // 2 else ANSWER_CHARS
    return text[:keep] + '\n[report cut here: it was longer than the limit]'


def _stored_preview(text: str, scope: str) -> str:
    """Store the full report and return a preview that names its reference ('' on any failure)."""
    try:
        import tool_result_shaper
        import tool_result_store

        ref = tool_result_store.put(text, scope=scope, tool=TOOL, kind='text')
        return tool_result_shaper.build_text_preview(text, ref, ANSWER_CHARS) if ref else ''
    except Exception:  # noqa: BLE001
        return ''


def _refusal(task: str) -> str:
    """Why this scout must not start, or '' when it may."""
    if len(task) < MIN_TASK_CHARS:
        return (
            'ERROR: `task` is too short. The scout knows nothing about this conversation: '
            'say which source, the exact period and what to return.'
        )
    if not available():
        return _do_it_yourself('scouts are switched off on this install')
    if in_scout():
        return _do_it_yourself('a scout cannot send another scout')
    if max_parallel() <= _active:
        return _do_it_yourself(f'{_active} scouts are already running')
    return ''


def _header(report: dict, seconds: int) -> str:
    """The line placed above the findings: which model read the data, how long, what it cost."""
    usage = report.get('usage')
    usage = usage if isinstance(usage, dict) else {}
    facts = [f'model={report.get("model") or "background model"}', f'{seconds}s']
    tokens_in, tokens_out = usage.get('input'), usage.get('output')
    if tokens_in or tokens_out:
        facts.append(f'tokens in={int(tokens_in or 0)} out={int(tokens_out or 0)}')
    return (
        f'Scout report ({", ".join(facts)}). It read the data on a separate model; '
        'check any number you will quote that looks off by querying its REFS with naota_query.'
    )


async def run(vault_root: str, task: str, effort: str = 'careful') -> str:
    """Run one scout end to end. Always returns text for the calling model; never raises."""
    global _active
    brief = str(task or '').strip()
    refused = _refusal(brief)
    if refused:
        return refused

    wants_quick = str(effort or '').strip().lower() == 'quick'
    tag = TAG_QUICK if wants_quick else TAG_CAREFUL
    # Keep the caller's turn identity; only mark the job so the hub knows this is a scout.
    scout_turn = dict(turn_context.current() or turn_context.make('scout'))
    scout_turn['job'] = f'{JOB_PREFIX}{secrets.token_hex(6)}'
    binding = turn_context.bind(scout_turn)
    brain = str(vault_root or '')
    limit = wall_seconds()
    began = time.time()
    _active += 1
    try:
        pending = _runner(brain, build_prompt(brief), tag, limit)
        report = await asyncio.wait_for(pending, timeout=limit + _SLACK_S)
    except asyncio.TimeoutError:
        return _do_it_yourself(f'it was still working after {limit} seconds')
    except Exception as exc:  # noqa: BLE001 - the main model can always do the read itself
        return _do_it_yourself(f'{type(exc).__name__}: {str(exc)[:200]}')
    finally:
        _active -= 1
        turn_context.reset(binding)

    if not isinstance(report, dict):
        report = {}
    findings = str(report.get('text') or '').strip()
    if not findings:
        problem = str(report.get('error') or '').strip()
        return _do_it_yourself(problem[:300] or 'it returned nothing')
    header = _header(report, int(time.time() - began))
    body = await asyncio.to_thread(_fit_answer, findings, brain)
    return f'{header}\n\n{body}'


def build(vault_root, mode: str) -> tuple:
    """Return (tool spec, route entry) for one tool list."""

    async def call_scout(args):
        params = args if isinstance(args, dict) else {}
        return await run(
            str(vault_root or ''), params.get('task'), params.get('effort') or 'careful'
        )

    tool_spec = dict(
        fn=TOOL,
        server='naota',
        name=TOOL,
        namespace='naota',
        description=DESCRIPTION,
        schema=SCHEMA,
    )
    # Deliberately not a core tool: scouts are for the occasional heavy read, so this one sits
    # behind the tool search, which mentions it in a single line (mcp_hub.SCOUT_HINT).
    route_entry = dict(
        call=call_scout,
        source_type='builtin',
        source_id='naota',
        effect='read',
        required_mode='readonly',
        health='healthy',
    )
    return tool_spec, route_entry
