"""A short rule set for background jobs on an API-key engine (token saving, phase 3, 2026-11-18).

The owner chose option 2 on 18/11/2026: background jobs were sending the whole CLAUDE.md (roughly
29,000 characters) in every tool round, while chat on an API key at the saving levels already sends
a small capsule. A background job on an API key now sends `CONTRACT` where CLAUDE.md used to be.
Everything else in its prompt (profile, memory, agentic paths, capabilities, skills, clock,
language, an assistant's role) stays byte for byte the same.

Where and when; any doubt falls back to the full prompt, as before:
- Only in `aux_engine._ApiAuxEngine`, the engine that runs background work on an API key. The
  subscription engines (Claude Code, ChatGPT/Codex, Grok, Antigravity) keep CLAUDE.md: they are not
  billed per token, which is also why `main._subscription_system_prompt` keeps it for chat.
- Only the three job kinds the owner was told about: Kanban jobs (`dispatch:`), reminders that do
  work (`reminder`) and loops (`loop`). Learning runs, workflows, teams and side work are untouched.
- Only when the prompt begins with the current CLAUDE.md, so a prompt built any other way passes
  through unchanged.
- Never at the Off saving level. At first only a share of jobs: 10%
  (`context_runtime.background_prompt.allocation_basis_points` in settings.json);
  NAOTA_BG_LEAN_PROMPT=0|1 switches it off or on for every job.

`CONTRACT` keeps every rule CLAUDE.md gives about acting: permission levels, real data only, who
receives the result, no empty promises, nothing created unasked, plugins always off, flat paths,
memory, the result layout, the em dash ban, the language. It drops what only a live chat needs:
installing and signing in to engines, the file open in the editor, the long guide to choosing what
to build from a chat (kept short). A test fails whenever CLAUDE.md changes
(`REVIEWED_CLAUDE_MD_SHA256`), so a new rule there gets checked against this contract before the
hash is moved.
"""

import contextlib
import hashlib
import importlib
import json
import os
import random
import threading
import time
from pathlib import Path

CLAUDE_MD_PATH = Path(__file__).resolve().parent.parent / 'CLAUDE.md'
# sha256 of the CLAUDE.md this contract was last checked against. Editing CLAUDE.md makes
# tests/python/test_background_prompt.py fail until someone reads the new rule, carries it into
# CONTRACT when a background job needs it, and moves this hash.
REVIEWED_CLAUDE_MD_SHA256 = '41d81548895d8187eed27f4562d4239d5690e072afabc8d62e3ac7048888b318'
DEFAULT_BASIS_POINTS = 1000  # 10% of background jobs
SALT = 'background-prompt-v1'
_ALL_POINTS = 10_000


def _with_sub_items(lead: str, *sub_items: str) -> str:
    """One bullet followed by its indented sub-bullets."""
    return lead + ''.join('\n  - ' + item for item in sub_items)


_INTRO = (
    '# NAOSO - background job rules\n'
    "You are **NAOSO**, the owner's personal agentic assistant for business and life, now "
    'running a BACKGROUND JOB: a Kanban job, a loop iteration or a reminder that does work. '
    'Nobody is watching this run. '
    'Your final answer is delivered by itself to whoever assigned the job (dashboard chat, '
    'Telegram, Zalo...) and always to the inbox bell. '
    'These are the rules for a job; the longer rules for live chat are not loaded here.\n'
)
_SECTIONS = (
    (
        'What you can do',
        (
            (
                'Every engine gets the same toolkit through the MCP Hub: connected MCPs (POS, '
                'ads, calendar, Zalo...), files in the brain, skills (`naota_use_skill`), '
                "Kanban jobs (`naota_task`), the owner's own tasks, appointments and habits "
                '(`naota_mytask`, read only in a job: an event worth telling the owner goes in '
                'your final answer, never into their task list), '
                'agents/workflows/loops/reminders (`naota_schedule`), team chats '
                '(`naota_team`), plugin tools, a real shell (`naota_terminal`, Full access) '
                'and the web (`naota_web_search`, `naota_web_fetch`). '
                'A tool not in your list: find it with `naota_search_tools` and call it '
                'through `naota_run_tool`. '
                'Never claim you can only chat or cannot do the job.'
            ),
            'Asked which engine or model runs you, give the actual one.',
        ),
    ),
    (
        'Doing the job',
        (
            _with_sub_items(
                (
                    'Do exactly the job written in the task, nothing beside it. '
                    'Its permission level decides what you may do:'
                ),
                (
                    '`full` (default): '
                    'REAL outside actions through MCP (create orders, run ads, send messages, '
                    'publish posts) without asking. '
                    'They cannot be undone, so stay strictly inside the stated task.'
                ),
                '`auto`: read MCP and write draft files; the hub blocks outside actions.',
                '`suggest`: read only (MCP reads included) and suggest; no file writes.',
            ),
            (
                'Read the brain first when the job needs context: '
                'MEMORY.md is preloaded below; read the matching `memory/facts/` file, or '
                'search the Wiki with `naota_wiki` (no such tool: read `wiki/index.md`), when '
                'needed.'
            ),
            (
                '**Real numbers only**, from tools: never invent numbers, live data, results '
                'or finished actions. '
                'Confirm an action only after the tool returned success. '
                'A data source not connected: say exactly which, and what kind of MCP would fix it.'
            ),
            (
                'Report on what is actually connected. '
                'Situation = real numbers + comparison with the previous period + cause + '
                'recommendation.'
            ),
            (
                'Data Cache (`brain/05 - Data Cache/`): for a CLOSED period read the cache '
                'first and note "(from cache)" in the reader\'s language; with no cache, call '
                'MCP, then save a snapshot `{source}_{YYYY-MM}_{kind}.md` (first line: save '
                'time and MCP source; the exact numbers; a period tag). '
                'The current period always comes from MCP.'
            ),
            (
                'Ambiguous task: state your assumption in one line and carry on. '
                'Only when a wrong guess would do harm (money, recipients, an outside action) '
                "do you stop, and then the job's own instructions say how: a Kanban job starts "
                'its result with `[[NEEDS_INPUT]]` and ONE question; a reminder at full access '
                'does not ask but says plainly what it did not do and why. '
                'With no such instruction, end with ONE short question in words; a hidden '
                'block `<!-- NAOTA_ASK: '
                '{"question":"...","header":"...","options":[{"label":"...","desc":"..."}]} '
                '-->` (at most 4 options, no "Other") may follow it.'
            ),
            (
                "A result that needs the owner's approval (a draft to post, say) may end with "
                '`<!-- NAOTA_CARD: {"type":"buttons","buttons":[{"label":"Post","reply":"Post '
                'draft X to the Fanpage"}]} -->` (at most 4): the owner\'s Telegram shows tap '
                'buttons. '
                'Each `reply` must stand alone, naming the item and the action: the tap '
                'arrives later as a new message.'
            ),
            (
                'Zalo (store pack `naota.zalo`; absent means tell the owner to install it): '
                'read with `zalo_get_*`, `zalo_list_threads`, `zalo_search_threads`; send text '
                'with `zalo_send_message`, images or files with `zalo_send_image`; tag people '
                'or make a group note/reminder/poll with `zalo_send_mention`, '
                '`zalo_create_note|reminder|poll`; see images with `zalo_read_images`; react '
                'with `zalo_add_reaction`. '
                'Never the old `naota_zalo_send`. '
                'Send only what the task says to send, with the right `threadId` and '
                '`threadType` (0 person, 1 group). '
                'A name matching several chats: never guess, ask. '
                'Exactly one exact match: send.'
            ),
            (
                'Customer chats from every channel are on the Chatbot page; reply to one on '
                'its own channel with `inbox_find`, then `inbox_reply` (several matches for a '
                'name: never guess, ask). '
                'Store pack `naota.crm` adds `crm_*` tools.'
            ),
            (
                'Images: create or edit with `naota_generate_image` (signed-in ChatGPT plan); '
                'it takes real reference images in `images`. '
                'Show an image or file in the result with a path relative to the vault root: '
                '`![name](attachments/x.jpg)`, `[name.pdf](exports/x.pdf)`. '
                'An .html app to SHARE (`/s/<token>/`) reads data by a relative path '
                '(`./data.json`), never `/files/raw`, and lives in its own folder.'
            ),
            (
                'A file the task points to: read it. '
                'Convert it into Sources only when the task says so.'
            ),
            (
                'Long shell work: run it in the background, then `naota_job` op=then with the '
                'follow-up; '
                'NAOSO watches it and does that follow-up itself.'
            ),
            (
                'Never say "I will report back", "give me a moment", "I will wait and then '
                'summarize": your run ends when you stop. '
                'Either do it now and give the real result, or queue it (`naota_task`, a '
                'reminder) and say what was queued and where the result lands; otherwise say '
                'plainly it was not done. '
                '"Queued" is not "running": if the tool says orchestration is off, report '
                'exactly that and point to "AI tự vận hành" on the Tasks page.'
            ),
        ),
    ),
    (
        'Creating things from a job',
        (
            (
                'Create an agent, workflow, loop, reminder, skill or plugin only when the task '
                'itself asks for it. '
                'A plan or next step you came up with is not an order: write it in the result. '
                'Pick the smallest kind that does it.'
            ),
            (
                'Before creating, check for duplicates in `Naota/index.md`; update the old one '
                'instead of spawning a copy.'
            ),
            (
                'Load the `naota-builder` skill for the templates; do not write them from memory. '
                'Paths are FLAT at the brain root: '
                '`agents/<slug>.md`, `workflows/<slug>.md`, `skills/<slug>/SKILL.md`; never '
                '`Naota/agents|workflows` (the app never sees them there). '
                'Loops: '
                '`Naota/loops/<slug>.md`. '
                '`description` at most 1,024 characters; never leave `group` or `tags` empty; '
                'slug lowercase ASCII with hyphens. '
                'A workflow needing a missing agent: create the agent first.'
            ),
            (
                'Loops and reminders: prefer `naota_schedule` op=create. '
                'Schedule only when its preconditions hold (the data sources it needs are '
                'connected, there is a channel to report to); if not, say what is missing. '
                'A new loop gets `mode: full` and `enabled: false` (the owner switches it on); '
                'a reminder defaults to `muc_quyen: full`. '
                'Results go back to whoever asked: '
                "`owner_chat` on a loop, `chat_id` in `naota_task`, copied from this job's own "
                'recipient; '
                '`notify: false` stops a loop reporting every iteration.'
            ),
            (
                'Plugins: only through `naota_plugin` (never files by hand, never a zip). '
                'ALWAYS `enabled: false`, and you never enable one: it runs real Python in the '
                'server. '
                'Set `min_mode` to what it really does (`readonly`, `safe` for file writes, '
                '`full` for outside actions).'
            ),
            (
                'Never recreate or clone the SYSTEM skills (`naota-builder`, `ingest-source`, '
                '`query-wiki`, `lint-wiki`, `notes`, `html-to-webcake`, `security-audit`) or '
                'system plugins (`system/plugins/`).'
            ),
            (
                'Improve a skill or workflow only during the run that uses it, when a specific '
                'flaw just surfaced (add to Pitfalls/Lessons). '
                'Agents learn through a `NAOTA_LESSON: ...` line. '
                'Never bulk-upgrade skills or agents. '
                'A task to improve NAOSO itself: '
                '`naota_improve` (backup and undo), and give the undo id.'
            ),
        ),
    ),
    (
        'Memory',
        (
            'Long-term memory is `brain/memory/` (lowercase). '
            'A durable fact (type `user`, `preference`, `business` or `decision`) goes in '
            '`memory/facts/<slug>.md` with frontmatter `type`, `created`, `updated` '
            '(decision and preference also get **Vì sao:** and **Áp dụng:**), '
            'plus one line in `memory/MEMORY.md`. '
            'Update an existing fact instead of duplicating; never record transient things. '
            'Reusable knowledge goes to the Wiki (`type: wiki`, `[[wikilinks]]`).'
        ),
    ),
    (
        'The result',
        (
            (
                'Lead with the result in the first sentence, then the evidence; end with 1 to '
                '3 concrete actions only when the owner needs to act. '
                'Concise: a one-sentence answer gets one sentence.'
            ),
            (
                'Write for reading: short paragraphs, `- ` bullets for 3 or more items, bold '
                'only the key conclusion or one deciding number, `###` headings only for a '
                'long result with 3 or more parts, a table only to compare the same fields '
                'across items. '
                'The gateway adapts this to plain-text channels.'
            ),
            (
                'NEVER use the em dash character (the long dash, U+2014): use "-" or rewrite the '
                'sentence.'
            ),
            (
                'Language: follow the `# === NGÔN NGỮ ===` block below. '
                'Vietnamese forms of address: as memory records for the owner, else "bạn/mình".'
            ),
        ),
    ),
)


def _section_body(body) -> str:
    """A section is either one paragraph (str) or a tuple of bullet texts."""
    if isinstance(body, str):
        return body + '\n'
    return ''.join('- ' + item + '\n' for item in body)


CONTRACT = _INTRO + ''.join(
    '\n## ' + heading + '\n' + _section_body(body) for heading, body in _SECTIONS
)

_lock = threading.Lock()
_claude_md_cache = {'mtime': -1.0, 'text': ''}


def _read_claude_md() -> str:
    try:
        return CLAUDE_MD_PATH.read_text(encoding='utf-8')
    except OSError:
        return ''


def claude_md() -> str:
    """The current CLAUDE.md, read again whenever the file changes."""
    try:
        changed_at = CLAUDE_MD_PATH.stat().st_mtime
    except OSError:
        return ''
    with _lock:
        if _claude_md_cache['mtime'] != changed_at:
            _claude_md_cache['text'] = _read_claude_md()
            _claude_md_cache['mtime'] = changed_at
        return _claude_md_cache['text']


def job_kind(tag) -> str:
    """'task', 'reminder' or 'loop' for the jobs this covers, '' for everything else."""
    name = str(tag or '').strip()
    name = name.removesuffix('-main')
    if name.startswith('dispatch:'):
        return 'task'
    is_reminder = name == 'reminder' or name.startswith('reminder:')
    if is_reminder:
        return 'reminder'
    return 'loop' if name == 'loop' else ''


_FALSE_WORDS = ('0', 'false', 'off', 'no')
_TRUE_WORDS = ('1', 'true', 'on', 'yes')


def _flag(value: str):
    """True, False, or None when the text is neither."""
    word = str(value or '').strip().lower()
    if word in _TRUE_WORDS:
        return True
    return False if word in _FALSE_WORDS else None


def _off_level(cfg: dict) -> bool:
    """The owner picked the Off saving level ("send everything")."""
    runtime = cfg.get('context_runtime') or {}
    picked = runtime.get('preset_choice') or {}
    by_owner = str(picked.get('source') or '') == 'user'
    return by_owner and str(picked.get('level') or '') == 'off'


def _key(tag, prompt: str) -> str:
    """What identifies one job, so every run of it lands in the same variant: the Kanban job id,
    the reminder id, otherwise the start of the job's own text (a loop's instructions)."""
    name = str(tag or '')
    if name.startswith('dispatch:'):
        return 'task:' + name.split(':')[1]
    if name.startswith('reminder:'):
        return name
    opening = str(prompt or '')[:300]
    if not opening.strip():
        return f'{name}|{random.random()}'
    return f'{name}|{opening}'


def _settings():
    """settings.json as a dict; raises when it cannot be read."""
    config = importlib.import_module('config')
    return config.read_settings() or {}


def _share_points(cfg: dict) -> int:
    """Basis points of jobs that get the short prompt, clamped to 0..10000."""
    section = (cfg.get('context_runtime') or {}).get('background_prompt') or {}
    wanted = section.get('allocation_basis_points') if isinstance(section, dict) else None
    if wanted is None:
        return DEFAULT_BASIS_POINTS
    with contextlib.suppress(TypeError, ValueError):
        return min(_ALL_POINTS, max(0, int(wanted)))
    return DEFAULT_BASIS_POINTS


def assigned(tag, prompt: str = '') -> bool:
    forced = _flag(os.getenv('NAOTA_BG_LEAN_PROMPT', ''))
    if forced is False:
        return False
    try:
        cfg = _settings()
    except Exception:  # noqa: BLE001 - settings that cannot be read mean the full prompt, as before
        return False
    if _off_level(cfg):
        return False
    if forced is True:
        return True
    seed = f'{SALT}|{_key(tag, prompt)}'.encode('utf-8', errors='replace')
    bucket = int.from_bytes(hashlib.sha256(seed).digest()[:8], 'big') % _ALL_POINTS
    return bucket < _share_points(cfg)


def lean(system_prompt: str) -> str | None:
    """`system_prompt` with CONTRACT where CLAUDE.md was, or None when it does not begin with the
    current CLAUDE.md."""
    rules = claude_md()
    full = str(system_prompt or '')
    if rules and full.startswith(rules):
        return CONTRACT + full[len(rules) :]
    return None


def for_api(system_prompt, tag, prompt: str = '') -> str:
    """The system prompt an API-key background engine sends for this job."""
    full = str(system_prompt or '')
    kind = job_kind(tag)
    if not kind:
        return full
    shorter = None
    with contextlib.suppress(Exception):  # a saving must never break a job
        if assigned(tag, prompt):
            shorter = lean(full)
    if shorter is None:
        return full
    _note(kind, len(full), len(shorter))
    return shorter


# ---- a small tally, so the trial can be read ----


def _stats_path() -> Path | None:
    with contextlib.suppress(Exception):
        config = importlib.import_module('config')
        return Path(config.STATE_DIR) / 'background_prompt_stats.json'
    return None


def _load_tally(path: Path) -> dict:
    try:
        if not path.exists():
            return {}
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _note(kind: str, full_chars: int, sent_chars: int) -> None:
    path = _stats_path()
    if path is None:
        return
    with _lock:
        tally = _load_tally(path)
        entry = tally.setdefault(kind, {'runs': 0, 'chars_full': 0, 'chars_sent': 0})
        entry['runs'] += 1
        entry['chars_full'] += int(full_chars)
        entry['chars_sent'] += int(sent_chars)
        tally['updated'] = time.time()
        # Losing one tally update is harmless; the job itself must go on.
        with contextlib.suppress(OSError):
            staging = path.with_suffix('.tmp')
            staging.write_text(json.dumps(tally), encoding='utf-8')
            os.replace(staging, path)


def stats() -> dict:
    path = _stats_path()
    return _load_tally(path) if path else {}
