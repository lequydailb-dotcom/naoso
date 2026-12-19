"""Self-improvement from the owner's own chats: skills, agents and workflows get better from real slips.

Nobody signs off on anything here; Naota learns while it works. In three stages:

1. Record. Each chat turn that loaded a skill, each turn of an agent chat and each finished workflow
   run the owner started becomes an episode. Whatever the owner writes next in that chat is kept as
   its follow-up, because a correction, a redo or a complaint is the signal we learn from.
2. Review. Later a text-only model call reads the episode and answers `ok`, `mistake` or `unsure`.
   A mistake comes back with what went wrong, what the right behaviour was and one test case that
   stands on its own.
3. Improve. Once a target has gathered enough mistakes, Naota writes a test set with grading
   criteria and runs the improvement loop (Harness² sequential recursion; ties go to the current
   version; a sealed, paired verdict; a regression gate). The new text goes live only on a "helped"
   verdict, and the previous text is kept so the owner can undo.

No step uses tools or MCP, so learning can never send, buy or publish anything. Daily caps on
reviews and runs, a rest period per target and a minimum mistake count keep the spending small.

The server hands in engines and file access through `Host`; tests pass fakes, the product passes
the brain's chosen engine.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import improvement_loop as L
from improvement_store import ConflictError

# Limits. Each one bounds how much model time learning may spend.
JUDGE_PER_DAY = 40
RUNS_PER_DAY = 1
MIN_MISTAKES = 3
COOL_DOWN_S = 3 * 86400
SKIP_UNTESTABLE_S = 14 * 86400
# An episode with no follow-up is reviewed once it is this old.
READY_AFTER_S = 2 * 3600
# An episode still unreviewed at this age is given up on.
EXPIRE_AFTER_S = 7 * 86400
MISTAKE_TTL_S = 30 * 86400
JUDGE_BATCH = 3
JUDGE_ATTEMPTS = 3
MIN_CASES = 16
MAX_CASES = 24
MIN_SEALED = 10
MIN_TUNING = 3
TEXT_LIMIT = 6000
KINDS = ('skill', 'agent', 'workflow')
KEEP_EPISODES_S = 30 * 86400

_TEMPLATE_SLOT = re.compile(r'\{\{\s*\w+\s*\}\}')
# Channels where the speaker is not the owner: nothing said there is a correction from the owner.
_FOREIGN_CHANNELS = ('team', 'teammate', 'bot', 'chatbot')
_SKILL_FILE = re.compile(r'(?:^|[\\/])skills[\\/]([^\\/]+)[\\/]SKILL\.md$', re.IGNORECASE)
_EPISODE_INSERT = (
    'INSERT INTO episodes(id, brain, kind, slug, session_id, answer_mid, request, answer, '
    'follow_up, extra, created_at, state, verdict, judged_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)'
)

# The server installs a callback here: (brain root, session id, skill slug) -> None.
SKILL_USE_HOOK = [None]


class EngineError(Exception):
    """A model call failed; the episode stays in the queue and is tried again later."""


def placeholders(text: str) -> set:
    return set(_TEMPLATE_SLOT.findall(text or ''))


def check_candidate(kind: str, text: str, original: str) -> str:
    """Screen any text before it can go live, the same way an owner-applied procedure is screened:
    no host markers, nothing that overrules the owner, no settings lines. A workflow task must keep
    exactly the placeholders it started with."""
    import improvement_agent

    if kind == 'agent':
        return improvement_agent.validate_procedure(text)
    problem = improvement_agent.unsafe_reason(text, original)
    if problem:
        raise ValueError(problem)
    if kind == 'workflow' and placeholders(text) != placeholders(original):
        raise ValueError('workflow_placeholders_changed')
    return text


def note_skill_use_hook(root, session_id: str, slug: str) -> None:
    callback = SKILL_USE_HOOK[0]
    if callback is not None:
        callback(root, session_id, slug)


def skill_from_tool(name: str, args: dict) -> str:
    """Which skill a native engine tool call loads, or "". Covers Claude Code's `Skill` tool and a
    plain read of `skills/<slug>/SKILL.md`. The hub's own `naota_use_skill` is left out on purpose:
    the hub records that one itself with a checked slug."""
    if not isinstance(args, dict):
        return ''
    if name == 'Skill':
        chosen = args.get('skill') or args.get('command') or args.get('name') or ''
        return str(chosen).strip().lstrip('/')
    if name.endswith('naota_use_skill'):
        return ''
    if name not in ('Read', 'read_file', 'naota_read_file'):
        return ''
    found = _SKILL_FILE.search(str(args.get('file_path') or args.get('path') or ''))
    return found.group(1) if found else ''


def _day_of(clock) -> str:
    return time.strftime('%Y-%m-%d', time.localtime(clock()))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _clip(text, limit: int = TEXT_LIMIT) -> str:
    text = str(text or '')
    if len(text) <= limit:
        return text
    return text[:limit] + '\n[...]'


def parse_json(text: str):
    """Pull the first JSON object out of a model reply, fenced or not."""
    text = str(text or '')
    first = text.find('{')
    last = text.rfind('}')
    if first < 0 or last <= first:
        raise ValueError('no_json')
    return json.loads(text[first : last + 1])


def target_key(kind: str, slug: str, step: int = -1) -> str:
    key = f'{kind}:{slug}'
    if kind == 'workflow':
        key += f'#{step}'
    return key


# ---------------------------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------------------------

# Table name -> (columns, primary key). Column order matters: some inserts are positional.
_TABLES = {
    'skill_uses': (
        'session_id TEXT, brain TEXT, slug TEXT, ts REAL',
        'session_id, brain, slug',
    ),
    'episodes': (
        'id TEXT PRIMARY KEY, brain TEXT, kind TEXT, slug TEXT, session_id TEXT, '
        'answer_mid INTEGER, request TEXT, answer TEXT, follow_up TEXT, extra TEXT, '
        'created_at REAL, state TEXT, verdict TEXT, judged_at REAL, attempts INTEGER DEFAULT 0',
        '',
    ),
    'mistakes': (
        'id TEXT PRIMARY KEY, brain TEXT, target TEXT, kind TEXT, slug TEXT, step INTEGER, '
        'episode_id TEXT, what TEXT, right_way TEXT, case_prompt TEXT, criteria TEXT, '
        'created_at REAL, run_id TEXT',
        '',
    ),
    'runs': (
        'id TEXT PRIMARY KEY, brain TEXT, target TEXT, kind TEXT, slug TEXT, step INTEGER, '
        'state TEXT, started_at REAL, finished_at REAL, verdict TEXT, report TEXT, '
        'applied INTEGER DEFAULT 0, undo TEXT, new_hash TEXT, undone_at REAL, error TEXT, '
        'proposal TEXT, base_sha TEXT',
        '',
    ),
    'counters': (
        'brain TEXT, day TEXT, judged INTEGER DEFAULT 0, runs INTEGER DEFAULT 0',
        'brain, day',
    ),
    'skips': ('brain TEXT, target TEXT, until REAL, reason TEXT', 'brain, target'),
}
_INDEXES = (
    ('episodes_state', 'episodes', 'state, created_at'),
    ('episodes_session', 'episodes', 'session_id, state'),
    ('mistakes_target', 'mistakes', 'brain, target, run_id'),
    ('runs_target', 'runs', 'brain, target, started_at'),
)
# Columns added after the first release; older databases get them on open.
_ADDED_COLUMNS = (
    ('episodes', 'attempts', 'INTEGER DEFAULT 0'),
    ('runs', 'proposal', 'TEXT'),
    ('runs', 'base_sha', 'TEXT'),
)


def _schema_sql() -> str:
    statements = []
    for table, (columns, key) in _TABLES.items():
        body = columns + (f', PRIMARY KEY({key})' if key else '')
        statements.append(f'CREATE TABLE IF NOT EXISTS {table}({body});')
        # Each table's indexes right after it, so the database is laid out as it always was.
        for name, indexed, columns in _INDEXES:
            if indexed == table:
                statements.append(f'CREATE INDEX IF NOT EXISTS {name} ON {table}({columns});')
    return '\n'.join(statements)


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as conn:
            conn.executescript(_schema_sql())
            for table, column, declaration in _ADDED_COLUMNS:
                present = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
                if column not in present:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN {column} {declaration}')

    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def write(self, fn):
        """Run `fn(connection)` inside one transaction; writers take turns."""
        with self._lock, closing(self._conn()) as conn:
            with conn:
                return fn(conn)

    def read(self, sql: str, args=()) -> list:
        with closing(self._conn()) as conn:
            return [dict(row) for row in conn.execute(sql, args).fetchall()]


# ---------------------------------------------------------------------------------------------
# What the server provides
# ---------------------------------------------------------------------------------------------


@dataclass
class Host:
    """The server side of the learner. Every callable is synchronous: the learner lives in a worker
    thread that has no event loop."""

    # (system, prompt) -> text, on the brain's engine, text only
    text_call: Callable[[str, str], str]
    # brain -> None; raises PermissionError when the engine cannot be used
    engine_ready: Callable[[str], None]
    # brain -> whether learning is allowed (the improvement policy is not "off")
    policy_on: Callable[[str], bool]
    # (brain, slug) -> a system or pack skill, which learning never edits
    skill_protected: Callable[[str, str], bool]
    # brain -> folder holding the workflow files
    workflows_dir: Callable[[str], Path]
    # (brain, slug) -> the agent file's text, "" when there is none
    agent_text: Callable[[str, str], str]
    # (brain, slug) -> {"text", "overlay_id", "procedure_id", "generation"}
    agent_procedure: Callable[[str, str], dict]
    # (brain, slug, text, overlay the run started from) -> undo info
    agent_apply: Callable[[str, str, str, dict], dict]
    # (brain, undo info) -> None
    agent_undo: Callable[[str, dict], None]
    # (session id, message id) -> the owner's reaction to that answer, as text
    reaction: Callable[[str, int], str] = lambda session_id, mid: ''
    workflow_run: Callable[[str], Optional[dict]] = lambda run_id: None
    # Where skill and workflow backups go.
    backups: Path = None
    # The background model chosen for self-learning on the Models page. Reviewing, writing cases,
    # grading and drafting revisions use it; only the test work itself runs on text_call, the
    # brain's own engine. None means text_call does everything.
    background_call: Optional[Callable[[str, str], str]] = None
    # The owner's "Tự học" page: switched on or not, the write mode (dry-run | suggest | auto) and
    # which kinds of target may learn.
    settings: Callable[[str], dict] = lambda brain: {
        'enabled': True,
        'mode': 'auto',
        'kinds': set(KINDS),
    }


# ---------------------------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------------------------

_TARGET_DESCRIPTION = {
    'skill': 'a skill (instructions the assistant loaded for this turn)',
    'agent': 'an assistant persona with its learned procedure',
    'workflow': 'a workflow (a chain of steps, each run by an assistant)',
}

_JUDGE_RULES = (
    'You review one piece of work an AI assistant did for its owner and decide whether the target '
    'below caused a mistake that better instructions would have avoided.\n'
)
_JUDGE_DEFINITION = (
    'Say "mistake" only when the work was wrong or not what the owner wanted (the owner\'s '
    "follow-up or reaction shows it, or the answer clearly breaks the request or the target's own "
    'instructions) AND clearer or different instructions in the target would have prevented it. '
    'A tool outage, missing data or the owner simply changing the subject is not a mistake of the '
    'target. When unsure, say "unsure".\n'
    'Important: the assistant following the target faithfully does NOT make the work right. When '
    'the owner corrects the work with a rule or convention the target does not state (or states '
    'wrongly), the target is missing that rule: that IS a mistake of the target.\n'
    "For a mistake, write one test case that reproduces it WITHOUT tools: the prompt is the owner's "
    'original request with every fact the assistant needs (prices, names, numbers), but NEVER the '
    'rule, convention or correction the answer should follow: that is what the target must teach, '
    'so it goes only into 2 to 5 short, checkable criteria a correct answer meets.\n'
)


def judge_prompt(kind: str, target_text: str, episode: dict, reaction: str) -> str:
    workflow = kind == 'workflow'
    shape = (
        '{"verdict": "ok|mistake|unsure", "what": "...", "right": "...", '
        '"case": {"prompt": "...", "criteria": ["..."]}'
    )
    if workflow:
        shape += ', "step": 0'
    parts = [
        _JUDGE_RULES,
        f'The target is {_TARGET_DESCRIPTION[kind]}.\n\n',
        _JUDGE_DEFINITION,
        'For a workflow, also give the index of the step at fault (0-based).\n' if workflow else '',
        'Return ONLY JSON: ' + shape + '}\n\n',
        f'## Target\n{_clip(target_text)}\n\n',
        f"## Owner's request\n{_clip(episode.get('request'), 3000)}\n\n",
        f"## Assistant's work\n{_clip(episode.get('answer'))}\n\n",
        f"## Owner's next message\n{_clip(episode.get('follow_up') or '(none yet)', 2000)}\n\n",
        f"## Owner's reaction\n{reaction or '(none)'}\n",
    ]
    return ''.join(parts)


def _mistake_listing(mistakes: list) -> str:
    blocks = []
    for number, item in enumerate(mistakes, start=1):
        blocks.append(
            f'### Mistake {number}\n'
            f"What went wrong: {item['what']}\n"
            f"Right behaviour: {item['right_way']}\n"
            f"Test prompt:\n{item['case_prompt']}\n"
            f"Criteria: {json.loads(item['criteria'])}"
        )
    return '\n\n'.join(blocks)


def _good_turns(oks: list) -> str:
    blocks = [
        f'### Good turn {number}\n'
        f"Request: {_clip(turn['request'], 800)}\n"
        f"Answer: {_clip(turn['answer'], 800)}"
        for number, turn in enumerate(oks, start=1)
    ]
    return '\n\n'.join(blocks) or '(none)'


def writer_prompt(kind: str, target_text: str, mistakes: list, oks: list) -> str:
    intro = (
        f'You write a test set to check whether a revised {kind} fixes real mistakes without '
        'breaking what works.\n'
        'Every case must be answerable WITHOUT tools or outside data: put all needed facts '
        '(prices, names, numbers) into the prompt. A prompt is a realistic request as the owner '
        'or a customer would write it and NEVER states the rules, conventions or corrections '
        'below: those are what the target must know, so they appear only in the criteria. If '
        'this kind of work cannot be tested that way, return {"testable": false}.\n'
    )
    recipe = (
        f'Write {MIN_CASES} to {MAX_CASES} cases. Each has a unique short family name, a prompt, '
        '2 to 5 short checkable criteria, and a type:\n'
        '- "mistake": one per mistake below, close to its test prompt;\n'
        '- "variant": 2 or 3 per mistake, the same trap in different situations (new facts, new '
        'wording);\n'
        '- "keep": at least 6 ordinary cases of this work the current version should keep getting '
        'right.\n'
        "Every criterion of every case, keep cases included, must agree with the owner's "
        'corrections below: where a correction applies to a keep case, its criteria follow the '
        'correction too; never write a case that expects the behaviour the owner corrected.\n'
        'Return ONLY JSON: {"testable": true, "cases": [{"family": "...", "type": '
        '"mistake|variant|keep", "prompt": "...", "criteria": ["..."]}]}\n\n'
    )
    material = (
        f'## Current {kind}\n{_clip(target_text)}\n\n'
        f'## Mistakes seen in real use\n{_mistake_listing(mistakes)}\n\n'
        f'## Turns that went well\n{_good_turns(oks)}\n'
    )
    return intro + recipe + material


GRADER_SYSTEM = (
    "You grade an AI assistant's answer against a list of criteria. Be strict and literal: an "
    'answer passes only if it meets every criterion. Return ONLY JSON: {"pass": true|false, '
    '"score": <fraction of criteria met, 0 to 1>, "feedback": "one sentence naming what is '
    'missing"}'
)


def grader_prompt(case_prompt: str, criteria: list, output: str) -> str:
    bullet_list = '\n'.join('- ' + str(item) for item in criteria)
    return (
        f'## Task\n{_clip(case_prompt, 3000)}\n\n'
        f'## Criteria\n{bullet_list}\n\n'
        f'## Answer\n{_clip(output, 4000)}\n'
    )


def _clean_case(row, families: set):
    """One writer row as (family, type, prompt, criteria), or None when it is unusable."""
    if not isinstance(row, dict):
        return None
    family = str(row.get('family') or '').strip()[:80]
    case_type = row.get('type')
    prompt = str(row.get('prompt') or '').strip()
    criteria = []
    for item in row.get('criteria') or []:
        if str(item).strip():
            criteria.append(str(item).strip()[:300])
    criteria = criteria[:5]
    if not family or family in families:
        return None
    if case_type not in ('mistake', 'variant', 'keep'):
        return None
    if not 10 <= len(prompt) <= 6000 or not criteria:
        return None
    return family, case_type, prompt, criteria


def build_cases(raw) -> list:
    """Turn the writer's output into loop cases. The mistakes and a third of the keep cases are
    used for tuning; the variants and the remaining keep cases stay sealed, so the verdict measures
    the same traps in situations the improver never saw."""
    if not isinstance(raw, dict) or raw.get('testable') is False:
        raise ValueError('untestable')
    rows, families = [], set()
    for entry in raw.get('cases') or []:
        cleaned = _clean_case(entry, families)
        if cleaned is not None:
            families.add(cleaned[0])
            rows.append(cleaned)
    rows = rows[:MAX_CASES]
    keeps = [row for row in rows if row[1] == 'keep']
    # A stable pick (by hash of the family name) so the same set splits the same way every time.
    tuned_keeps = sorted(keeps, key=lambda row: _digest(row[0]))[: max(1, len(keeps) // 3)]
    tuned_families = {row[0] for row in tuned_keeps}
    tuning = [row for row in rows if row[1] == 'mistake' or row[0] in tuned_families]
    sealed = [row for row in rows if row not in tuning]
    if len(rows) < MIN_CASES or len(tuning) < MIN_TUNING or len(sealed) < MIN_SEALED:
        raise ValueError('cases_count')
    cases = []
    for number, (family, _type, prompt, criteria) in enumerate(tuning, start=1):
        cases.append(L.Case(f't{number:02d}', family, 'tuning', prompt, criteria))
    for number, (family, _type, prompt, criteria) in enumerate(sealed, start=1):
        cases.append(L.Case(f'q{number:02d}', family, 'qualification', prompt, criteria))
    return cases


# ---------------------------------------------------------------------------------------------
# The things that learn
# ---------------------------------------------------------------------------------------------


def split_frontmatter(text: str) -> tuple:
    text = text.lstrip('\ufeff').replace('\r\n', '\n')
    if not text.startswith('---\n'):
        return '', text
    close = text.find('\n---\n', 4)
    if close <= 0:
        return '', text
    return text[: close + 5], text[close + 5 :]


def workflow_steps(text: str) -> list:
    """The `steps` list of a workflow written in the steps format; [] for anything else."""
    import fastyaml
    import yaml

    front = split_frontmatter(text or '')[0]
    try:
        meta = fastyaml.safe_load(front[4:-5]) if front else None
    except yaml.YAMLError:
        return []
    steps = meta.get('steps') if isinstance(meta, dict) else None
    if not isinstance(steps, list):
        return []
    return steps if all(isinstance(step, dict) for step in steps) else []


def _valid_step(step, count) -> bool:
    """`count` is a number or a function giving it; a function is only called for a real int step."""
    if not isinstance(step, int) or isinstance(step, bool):
        return False
    return 0 <= step < (count() if callable(count) else count)


def _write_atomically(path: Path, data: bytes, suffix: str) -> None:
    temporary = path.with_name(path.name + suffix)
    temporary.write_bytes(data)
    os.replace(temporary, path)


@dataclass
class Target:
    kind: str
    slug: str
    step: int
    # The text the learner rewrites.
    text: str
    # A version of that text -> the system prompt of the assistant doing the work.
    system: Callable[[str], str]
    prompt: Callable[[str, str], str] = lambda version, case_prompt: case_prompt
    meta: dict = field(default_factory=dict)


class Targets:
    def __init__(self, host: Host):
        self.host = host

    def read(self, brain: str, kind: str, slug: str, step: int = -1) -> Optional[Target]:
        loader = getattr(self, f'_load_{kind}')
        return loader(brain, slug, step)

    def _load_skill(self, brain, slug, step):
        import skill_router as SR

        if self.host.skill_protected(brain, slug):
            return None
        asset = SR.read_skill_asset(Path(brain), slug)
        if asset is None:
            return None
        front, body = split_frontmatter(asset.content.decode('utf-8'))

        def system(version):
            return (
                'You are a Naota assistant. Follow the skill below.\n\n<skill>\n'
                + version
                + '\n</skill>'
            )

        meta = {'hash': asset.content_hash, 'front': front, 'path': asset.relative_path}
        return Target('skill', slug, -1, body.strip(), system, meta=meta)

    def _load_agent(self, brain, slug, step):
        agent_file = self.host.agent_text(brain, slug)
        if not agent_file:
            return None
        persona = split_frontmatter(agent_file)[1].strip()
        current = self.host.agent_procedure(brain, slug) or {}

        def system(version):
            if not version.strip():
                return persona
            return persona + '\n\n# Learned procedure\n' + version

        return Target(
            'agent', slug, -1, str(current.get('text') or ''), system, meta={'current': current}
        )

    def _load_workflow(self, brain, slug, step):
        path = Path(self.host.workflows_dir(brain)) / f'{slug}.md'
        if not path.is_file():
            return None
        raw = path.read_bytes()
        steps = workflow_steps(raw.decode('utf-8'))
        if not _valid_step(step, len(steps)):
            return None
        helper = str(steps[step].get('agent') or '')
        persona = ''
        if helper:
            persona = split_frontmatter(self.host.agent_text(brain, helper) or '')[1].strip()

        def system(version):
            return persona or 'You are a Naota assistant doing one step of a workflow.'

        # Exactly what the workflow runner sends: the placeholders filled in and nothing added.
        # The first step has no previous output.
        def prompt(version, material):
            previous = material if step > 0 else ''
            return version.replace('{{input}}', material).replace('{{prev}}', previous)

        meta = {'hash': hashlib.sha256(raw).hexdigest(), 'path': str(path)}
        return Target(
            'workflow', slug, step, str(steps[step].get('task') or ''), system, prompt, meta
        )

    def apply(self, brain: str, target: Target, new_text: str, run_id: str) -> dict:
        """Put `new_text` live and return what `undo` needs to put the old text back."""
        new_text = check_candidate(target.kind, new_text, target.text)
        if target.kind == 'agent':
            started_from = target.meta.get('current') or {}
            undo_info = self.host.agent_apply(brain, target.slug, new_text, started_from)
            return {'kind': 'agent', **undo_info}
        backups = Path(self.host.backups)
        backups.mkdir(parents=True, exist_ok=True)
        if target.kind == 'skill':
            path, old, new = self._new_skill_file(brain, target, new_text)
        else:
            path, old, new = self._new_workflow_file(target, new_text)
        safe_slug = re.sub(r'[^A-Za-z0-9_.-]', '_', target.slug)
        backup = backups / f'{target.kind}-{safe_slug}-{run_id}.bak'
        backup.write_bytes(old)
        _write_atomically(path, new, f'.auto-{run_id}.tmp')
        return {
            'kind': target.kind,
            'path': str(path),
            'backup': str(backup),
            'new_hash': hashlib.sha256(new).hexdigest(),
        }

    @staticmethod
    def _new_skill_file(brain, target: Target, new_text: str):
        import skill_router as SR

        asset = SR.read_skill_asset(Path(brain), target.slug)
        if asset is None or asset.content_hash != target.meta['hash']:
            raise ConflictError('target_changed')
        path = Path(brain) / asset.relative_path
        old = path.read_bytes()
        new = (target.meta['front'] + new_text.rstrip() + '\n').encode('utf-8')
        return path, old, new

    @staticmethod
    def _new_workflow_file(target: Target, new_text: str):
        import fastyaml
        import yaml

        path = Path(target.meta['path'])
        old = path.read_bytes()
        if hashlib.sha256(old).hexdigest() != target.meta['hash']:
            raise ConflictError('target_changed')
        front, body = split_frontmatter(old.decode('utf-8'))
        meta = fastyaml.safe_load(front[4:-5])
        meta['steps'][target.step]['task'] = new_text.strip()
        header = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False)
        return path, old, ('---\n' + header + '---\n' + body).encode('utf-8')

    def undo(self, brain: str, info: dict) -> None:
        if info.get('kind') == 'agent':
            self.host.agent_undo(brain, info)
            return
        path = Path(info['path'])
        backup = Path(info['backup'])
        # If the owner or anything else edited the file after we did, leave their edit alone.
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != info['new_hash']:
            raise ConflictError('changed_since')
        _write_atomically(path, backup.read_bytes(), '.undo.tmp')


# ---------------------------------------------------------------------------------------------
# The learner
# ---------------------------------------------------------------------------------------------


def _episode_row(episode_id, brain, kind, slug, session_id, mid, request, answer, extra, now):
    return (
        episode_id,
        brain,
        kind,
        slug,
        session_id,
        mid,
        _clip(request, 4000),
        _clip(answer, 8000),
        None,
        extra,
        now,
        'pending',
        None,
        None,
    )


def _numbered_work(steps: list) -> str:
    return '\n\n'.join(
        f"### Step {item.get('i')} ({item.get('agent')})\n"
        f"Task: {_clip(item.get('task'), 800)}\n"
        f"Output: {_clip(item.get('output') or item.get('error'), 1500)}"
        for item in steps
    )


def _grade_from(reply: dict) -> dict:
    score = max(0.0, min(1.0, float(reply.get('score', 0))))
    return {
        'pass': bool(reply.get('pass')) and score >= 0.999,
        'score': score,
        'feedback': str(reply.get('feedback') or '')[:300],
    }


_SUMMARY_FIELDS = (
    'outcomes',
    'p_value',
    'base_pass_rate',
    'candidate_pass_rate',
    'regressions',
    'case_count',
)


class AutoLearner:
    def __init__(
        self, store: Store, host: Host, *, clock: Callable[[], float] = time.time, width: int = 3
    ):
        self.store = store
        self.host = host
        self.clock = clock
        self.width = width
        self.targets = Targets(host)
        self.background = host.background_call or host.text_call
        # Only one process runs the learner, so a run still marked running now was killed by a restart.
        stamp = self.clock()
        self.store.write(
            lambda conn: conn.execute(
                "UPDATE runs SET state='failed', error='interrupted', finished_at=? WHERE state='running'",
                (stamp,),
            )
        )

    def _allowed(self, brain: str, kind: str) -> bool:
        """True when this kind may learn: switched on on the "Tự học" page and the brain's improvement
        policy is not off."""
        try:
            config = self.host.settings(brain) or {}
        except Exception:  # noqa: BLE001 - settings we cannot read mean no learning
            return False
        return (
            bool(config.get('enabled'))
            and kind in set(config.get('kinds') or ())
            and self.host.policy_on(brain)
        )

    def _mode(self, brain: str) -> str:
        try:
            config = self.host.settings(brain) or {}
            return str(config.get('mode') or 'auto')
        except Exception:  # noqa: BLE001 - settings we cannot read mean a dry run
            return 'dry-run'

    # -- recording: no model calls, cheap enough for a request handler ------------------------

    def note_skill_use(self, brain: str, session_id: str, slug: str) -> None:
        if not session_id or not slug:
            return
        row = (session_id, brain, slug, self.clock())
        self.store.write(
            lambda conn: conn.execute('INSERT OR REPLACE INTO skill_uses VALUES(?,?,?,?)', row)
        )

    def observe_turn(
        self,
        brain: str,
        session_id: str,
        channel: str,
        request: str,
        answer: str,
        answer_mid,
        turn_started: float = 0,
    ) -> list:
        """Close one chat turn. Its request becomes the follow-up of this chat's open episodes from
        EARLIER turns, and the skills used in it (plus the agent, in an agent chat) become new
        episodes. Returns the ids of the new episodes."""
        channel_name = str(channel or '')
        if not session_id or channel_name.startswith(_FOREIGN_CHANNELS):
            return []
        now = self.clock()
        new_ids = []
        # A workflow run started during this very turn must not take the turn as its own follow-up.
        cutoff = turn_started or now - 5
        allowed = {kind for kind in KINDS if self._allowed(brain, kind)}
        forget_uses = 'DELETE FROM skill_uses WHERE session_id=? AND brain=?'
        if not allowed:
            self.store.write(lambda conn: conn.execute(forget_uses, (session_id, brain)))
            return []

        def record(conn):
            conn.execute(
                'UPDATE episodes SET follow_up=? WHERE session_id=? AND brain=? '
                "AND state='pending' AND follow_up IS NULL AND created_at<?",
                (_clip(request, 4000), session_id, brain, cutoff),
            )
            used = conn.execute(
                'SELECT slug FROM skill_uses WHERE session_id=? AND brain=?', (session_id, brain)
            )
            slugs = sorted({row[0] for row in used})
            conn.execute(forget_uses, (session_id, brain))
            subjects = [('skill', slug) for slug in slugs]
            if channel_name.startswith('agent:'):
                subjects.append(('agent', channel_name.split(':', 1)[1]))
            for kind, slug in subjects:
                if kind not in allowed:
                    continue
                episode_id = 'ep_' + secrets.token_hex(8)
                row = _episode_row(
                    episode_id,
                    brain,
                    kind,
                    slug,
                    session_id,
                    int(answer_mid or 0),
                    request,
                    answer,
                    '{}',
                    now,
                )
                conn.execute(_EPISODE_INSERT, row)
                new_ids.append(episode_id)

        self.store.write(record)
        return new_ids

    def observe_workflow(
        self,
        brain: str,
        slug: str,
        run_id: str,
        request: str,
        output: str,
        session_id: str = '',
        source: str = 'web',
    ) -> str:
        """Record a workflow run, but only one the owner started in person (Studio or a workflow chat).
        Unattended runs have nobody to react to them, and a busy loop would use up the day's reviews."""
        if source != 'web' or not session_id or not self._allowed(brain, 'workflow'):
            return ''
        episode_id = 'ep_' + secrets.token_hex(8)
        extra = json.dumps({'run_id': run_id})
        row = _episode_row(
            episode_id, brain, 'workflow', slug, session_id, 0, request, output, extra, self.clock()
        )
        self.store.write(lambda conn: conn.execute(_EPISODE_INSERT, row))
        return episode_id

    # -- background work: one unit per call, from a worker thread ------------------------------

    def _count(self, brain: str, column: str) -> int:
        found = self.store.read(
            f'SELECT {column} FROM counters WHERE brain=? AND day=?', (brain, _day_of(self.clock))
        )
        return int(found[0][column]) if found else 0

    def _bump(self, brain: str, column: str) -> None:
        day = _day_of(self.clock)

        def add_one(conn):
            conn.execute('INSERT OR IGNORE INTO counters(brain, day) VALUES(?,?)', (brain, day))
            conn.execute(
                f'UPDATE counters SET {column}={column}+1 WHERE brain=? AND day=?', (brain, day)
            )

        self.store.write(add_one)

    def _tidy(self, now: float) -> None:
        def sweep(conn):
            conn.execute(
                "UPDATE episodes SET state='expired' WHERE state='pending' AND created_at<?",
                (now - EXPIRE_AFTER_S,),
            )
            conn.execute(
                'DELETE FROM mistakes WHERE run_id IS NULL AND created_at<?', (now - MISTAKE_TTL_S,)
            )
            conn.execute('DELETE FROM skill_uses WHERE ts<?', (now - 86400,))
            conn.execute(
                "DELETE FROM episodes WHERE state!='pending' AND created_at<?",
                (now - KEEP_EPISODES_S,),
            )

        self.store.write(sweep)

    def step(self) -> dict:
        """Review a few ready episodes; when there are none, do one learning run. Says what it did."""
        self._tidy(self.clock())
        reviewed = self.judge_ready()
        if reviewed:
            return {'judged': reviewed}
        chosen = self.next_target()
        if chosen is None:
            return {}
        return {'run': self.learn(*chosen)}

    def _engine_usable(self, brain: str, cache: dict) -> bool:
        # An engine that cannot even start is not any one episode's fault, so nothing is closed for it.
        if brain not in cache:
            try:
                self.host.engine_ready(brain)
                cache[brain] = True
            except Exception:  # noqa: BLE001 - any failure means the engine is not usable now
                cache[brain] = False
        return cache[brain]

    def judge_ready(self) -> int:
        cutoff = self.clock() - READY_AFTER_S
        waiting = self.store.read(
            "SELECT * FROM episodes WHERE state='pending' AND (follow_up IS NOT NULL OR created_at<?) "
            'ORDER BY attempts, created_at LIMIT 50',
            (cutoff,),
        )
        usable, reviewed = {}, 0
        for episode in waiting:
            if reviewed >= JUDGE_BATCH:
                break
            brain = episode['brain']
            if not self._allowed(brain, episode['kind']):
                self._close(episode['id'], 'skipped', 'learning_off')
                continue
            if self._count(brain, 'judged') >= JUDGE_PER_DAY:
                continue
            if not self._engine_usable(brain, usable):
                continue
            try:
                self.judge(episode)
            except EngineError as problem:
                # The model call failed: try again on a later tick, and give up after a few tries.
                print(f'[auto-learning judge] {problem}', flush=True)
                attempts = int(episode.get('attempts') or 0) + 1
                self.store.write(
                    lambda conn: conn.execute(
                        'UPDATE episodes SET attempts=? WHERE id=?', (attempts, episode['id'])
                    )
                )
                if attempts >= JUDGE_ATTEMPTS:
                    self._close(episode['id'], 'skipped', 'engine_failed')
                return reviewed
            except Exception as problem:  # noqa: BLE001 - one broken episode must not hold up the rest
                self._close(episode['id'], 'skipped', f'error: {type(problem).__name__}'[:60])
            reviewed += 1
        return reviewed

    def _close(self, episode_id: str, state: str, verdict: str) -> None:
        values = (state, verdict, self.clock(), episode_id)
        self.store.write(
            lambda conn: conn.execute(
                'UPDATE episodes SET state=?, verdict=?, judged_at=? WHERE id=?', values
            )
        )

    def _save_mistake(self, brain, kind, slug, step, episode_id, reply, case, criteria) -> None:
        row = (
            'mk_' + secrets.token_hex(8),
            brain,
            target_key(kind, slug, step),
            kind,
            slug,
            step,
            episode_id,
            str(reply.get('what') or '')[:600],
            str(reply.get('right') or '')[:600],
            str(case['prompt'])[:6000],
            json.dumps(criteria, ensure_ascii=False),
            self.clock(),
            None,
        )
        self.store.write(
            lambda conn: conn.execute('INSERT INTO mistakes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)', row)
        )

    def judge(self, episode: dict) -> str:
        brain = episode['brain']
        kind = episode['kind']
        slug = episode['slug']
        extra = json.loads(episode.get('extra') or '{}')
        if kind == 'workflow':
            run = self.host.workflow_run(extra.get('run_id', '')) or {}
            reviewed_text = self._workflow_text(brain, slug)
            work = _numbered_work(run.get('steps') or [])
            final = (work + '\n\n### Final\n' + str(episode.get('answer') or '')).strip()
            episode = {**episode, 'answer': final}
        else:
            target = self.targets.read(brain, kind, slug)
            if target is None:
                self._close(episode['id'], 'skipped', 'target_unavailable')
                return 'skipped'
            reviewed_text = target.text if kind == 'skill' else target.system(target.text)
        if reviewed_text is None:
            self._close(episode['id'], 'skipped', 'target_unavailable')
            return 'skipped'
        reaction = ''
        if episode['answer_mid']:
            reaction = self.host.reaction(episode['session_id'], episode['answer_mid'])
        try:
            answer = self.background(
                'You are a careful reviewer. Answer with JSON only.',
                judge_prompt(kind, reviewed_text, episode, reaction),
            )
        except Exception as problem:  # noqa: BLE001 - every failure of the call is an engine failure
            raise EngineError(f'{type(problem).__name__}: {problem}') from problem
        self._bump(brain, 'judged')
        try:
            reply = parse_json(answer)
        except ValueError:
            self._close(episode['id'], 'judged', 'unsure')
            return 'unsure'
        verdict = reply.get('verdict')
        if verdict not in ('ok', 'mistake', 'unsure'):
            verdict = 'unsure'
        case = reply.get('case')
        if not isinstance(case, dict):
            case = {}
        criteria = [str(item).strip() for item in case.get('criteria') or [] if str(item).strip()][
            :5
        ]
        step = reply.get('step') if kind == 'workflow' else -1
        step_missing = kind == 'workflow' and not _valid_step(
            step, lambda: len(workflow_steps(reviewed_text))
        )
        has_case = bool(str(case.get('prompt') or '').strip()) and bool(criteria)
        if verdict == 'mistake' and (not has_case or step_missing):
            # A mistake that cannot become a test case has nothing to teach.
            verdict = 'unsure'
        if verdict == 'mistake':
            step = int(step) if kind == 'workflow' else -1
            self._save_mistake(brain, kind, slug, step, episode['id'], reply, case, criteria)
        self._close(episode['id'], 'judged', verdict)
        return verdict

    def _workflow_text(self, brain, slug):
        path = Path(self.host.workflows_dir(brain)) / f'{slug}.md'
        if not path.is_file():
            return None
        return path.read_bytes().decode('utf-8')

    def _resting(self, brain: str, key: str, now: float) -> bool:
        skipped = self.store.read(
            'SELECT 1 FROM skips WHERE brain=? AND target=? AND until>?', (brain, key, now)
        )
        if skipped:
            return True
        latest = self.store.read(
            'SELECT MAX(started_at) AS t FROM runs WHERE brain=? AND target=?', (brain, key)
        )
        return bool(latest and latest[0]['t'] and now - latest[0]['t'] < COOL_DOWN_S)

    def next_target(self) -> Optional[tuple]:
        now = self.clock()
        groups = self.store.read(
            'SELECT brain, target, kind, slug, step, COUNT(*) AS n FROM mistakes WHERE run_id IS NULL '
            'GROUP BY brain, target HAVING n>=? ORDER BY MIN(created_at)',
            (MIN_MISTAKES,),
        )
        for group in groups:
            brain = group['brain']
            # In "Chạy thử" Naota only reviews and records what it would learn.
            if not self._allowed(brain, group['kind']) or self._mode(brain) == 'dry-run':
                continue
            if self._count(brain, 'runs') >= RUNS_PER_DAY:
                continue
            if self._resting(brain, group['target'], now):
                continue
            return brain, group['kind'], group['slug'], group['step']
        return None

    def learn(self, brain: str, kind: str, slug: str, step: int = -1) -> dict:
        key = target_key(kind, slug, step)
        run_id = 'alr_' + secrets.token_hex(8)
        started = (run_id, brain, key, kind, slug, step, 'running', self.clock())
        self.store.write(
            lambda conn: conn.execute(
                'INSERT INTO runs(id, brain, target, kind, slug, step, state, started_at) '
                'VALUES(?,?,?,?,?,?,?,?)',
                started,
            )
        )

        def finish(state, verdict='', report=None, error='', applied=None):
            values = (
                state,
                self.clock(),
                verdict,
                json.dumps(report or {}, ensure_ascii=False),
                error,
                1 if applied else 0,
                json.dumps(applied) if applied else None,
                (applied or {}).get('new_hash'),
                run_id,
            )
            self.store.write(
                lambda conn: conn.execute(
                    'UPDATE runs SET state=?, finished_at=?, verdict=?, report=?, error=?, applied=?, '
                    'undo=?, new_hash=? WHERE id=?',
                    values,
                )
            )
            return {
                'run_id': run_id,
                'state': state,
                'verdict': verdict,
                'error': error,
                'applied': bool(applied),
            }

        try:
            return self._run(brain, kind, slug, step, key, run_id, finish)
        except L.EngineUnavailable as problem:
            return finish('failed', error=f'engine_unavailable: {problem}'[:300])
        except Exception as problem:  # noqa: BLE001 - a run must never be left marked running
            return finish('failed', error=f'{type(problem).__name__}: {problem}'[:300])

    def _shown_target(self, kind: str, target: Target) -> str:
        if kind == 'skill':
            return target.text
        if kind == 'agent':
            return target.system(target.text)
        return (
            f'Step task:\n{target.text}\n\nAssistant doing the step:\n{target.system(target.text)}\n'
            '(each test prompt is the material the step receives)'
        )

    def _run(self, brain, kind, slug, step, key, run_id, finish) -> dict:
        self.host.engine_ready(brain)
        mistakes = self.store.read(
            'SELECT * FROM mistakes WHERE brain=? AND target=? AND run_id IS NULL '
            'ORDER BY created_at DESC LIMIT 8',
            (brain, key),
        )
        target = self.targets.read(brain, kind, slug, step)
        if target is None or (kind == 'workflow' and not placeholders(target.text)):
            # Removed, protected, or a step that never sees its input: these mistakes cannot teach it.
            self.store.write(
                lambda conn: conn.execute(
                    'UPDATE mistakes SET run_id=? WHERE brain=? AND target=? AND run_id IS NULL',
                    (run_id, brain, key),
                )
            )
            return finish('skipped', error='target_unavailable' if target is None else 'untestable')
        self._bump(brain, 'runs')
        oks = self.store.read(
            'SELECT request, answer FROM episodes WHERE brain=? AND kind=? AND slug=? '
            "AND verdict='ok' ORDER BY judged_at DESC LIMIT 6",
            (brain, kind, slug),
        )
        shown = self._shown_target(kind, target)
        try:
            written = self.background(
                'You write test sets. Answer with JSON only.',
                writer_prompt(kind, shown, mistakes, oks),
            )
            cases = build_cases(parse_json(written))
        except ValueError as problem:
            if str(problem) == 'untestable':
                skip = (brain, key, self.clock() + SKIP_UNTESTABLE_S, 'untestable')
                self.store.write(
                    lambda conn: conn.execute('INSERT OR REPLACE INTO skips VALUES(?,?,?,?)', skip)
                )
            return finish('skipped', error=str(problem)[:200])

        improver_system = (
            f'You improve the instructions of a Naota {kind}. Keep their language and style.'
        )
        if kind == 'workflow':
            improver_system += ' Keep every {{placeholder}} exactly as it is.'

        def solve(version, case_prompt):
            return self.host.text_call(target.system(version), target.prompt(version, case_prompt))

        def improve(instructions):
            draft = self.background(improver_system, instructions)
            # Unsafe text is refused here, before it can take part in the run at all.
            check_candidate(kind, L.extract_skill(draft), target.text)
            return draft

        def check(case, output):
            graded = self.background(GRADER_SYSTEM, grader_prompt(case.prompt, case.answer, output))
            return _grade_from(parse_json(graded))

        lessons = '\n'.join(
            f"- What went wrong: {item['what']} Right behaviour: {item['right_way']}"
            for item in mistakes
        )
        loop = L.Loop(
            cases, solve=solve, improve=improve, check=check, width=self.width, context=lessons
        )
        result = loop.run(target.text, k=1, qualification_repeats=2, early_stop=True)
        report = self._report(result, cases)
        consumed = [(run_id, item['id']) for item in mistakes]
        self.store.write(
            lambda conn: conn.executemany('UPDATE mistakes SET run_id=? WHERE id=?', consumed)
        )
        outcome = result.report.get('verdict')
        if outcome != 'helped' or result.report.get('regressions'):
            return finish('done', result.report.get('verdict', 'keep_base'), report)
        if not self._allowed(brain, kind):
            # The owner switched learning off while the run was going.
            return finish('done', 'helped', {**report, 'not_applied': 'learning_off'})
        winner = check_candidate(kind, result.versions[result.chosen], target.text)
        if self._mode(brain) != 'auto':
            # "Đề xuất": everything is prepared and the owner presses Apply.
            proposal = (winner, _digest(target.text), run_id)
            self.store.write(
                lambda conn: conn.execute(
                    'UPDATE runs SET proposal=?, base_sha=? WHERE id=?', proposal
                )
            )
            return finish('done', 'helped', {**report, 'not_applied': 'suggest_mode'})
        applied = self.targets.apply(brain, target, winner, run_id)
        return finish('done', 'helped', report, applied=applied)

    @staticmethod
    def _report(result, cases) -> dict:
        report = dict(result.report)
        report['chosen'] = result.chosen
        report['tuning'] = result.tuning
        report['case_count'] = len(cases)
        report['case_list'] = [
            {
                'id': case.id,
                'family': case.family,
                'split': case.split,
                'prompt': _clip(case.prompt, 600),
                'criteria': case.answer,
            }
            for case in cases
        ]
        lost = set(result.report.get('regressions') or [])
        for row in result.report.get('cases') or []:
            if row.get('outcome') == 'loss':
                lost.add(row['case'])
        losing = [attempt for attempt in result.qualification if attempt.case_id in lost]
        report['lost_outputs'] = [
            {
                'case': attempt.case_id,
                'version': attempt.version,
                'repeat': attempt.repeat,
                'output': _clip(attempt.output, 1200),
                'feedback': attempt.feedback,
            }
            for attempt in losing[:12]
        ]
        return report

    # -- what the owner sees and can do -------------------------------------------------------

    def history(self, brain: str, limit: int = 20) -> list:
        runs = self.store.read(
            'SELECT id, target, kind, slug, step, state, verdict, started_at, finished_at, applied, '
            'undone_at, error, report, proposal FROM runs WHERE brain=? ORDER BY started_at DESC LIMIT ?',
            (brain, limit),
        )
        for run in runs:
            has_proposal = bool(run.pop('proposal'))
            run['proposed'] = has_proposal and not run['applied']
            report = json.loads(run.pop('report') or '{}')
            run['summary'] = {name: report.get(name) for name in _SUMMARY_FIELDS}
        return runs

    def stats(self, brain: str) -> dict:
        pending = self.store.read(
            "SELECT COUNT(*) AS n FROM episodes WHERE brain=? AND state='pending'", (brain,)
        )[0]['n']
        open_counts = self.store.read(
            'SELECT target, COUNT(*) AS n FROM mistakes WHERE brain=? AND run_id IS NULL GROUP BY target',
            (brain,),
        )
        return {
            'pending': pending,
            'mistakes': {row['target']: row['n'] for row in open_counts},
            'judged_today': self._count(brain, 'judged'),
            'runs_today': self._count(brain, 'runs'),
        }

    def _owned_run(self, brain: str, run_id: str) -> dict:
        found = self.store.read('SELECT * FROM runs WHERE id=? AND brain=?', (run_id, brain))
        if not found:
            raise ValueError('run_not_found')
        return found[0]

    def apply_proposal(self, brain: str, run_id: str) -> dict:
        """In "Đề xuất" mode the owner applies a helped result, and only over the exact text the run
        started from."""
        run = self._owned_run(brain, run_id)
        if run['applied']:
            # A retry after the first answer got lost.
            return {'run_id': run_id, 'applied': True}
        if not run['proposal']:
            raise ConflictError('nothing_to_apply')
        if not self.host.policy_on(brain):
            raise PermissionError('improvement_disabled')
        target = self.targets.read(brain, run['kind'], run['slug'], run['step'])
        if target is None or _digest(target.text) != run['base_sha']:
            raise ConflictError('changed_since')
        applied = self.targets.apply(brain, target, run['proposal'], run_id)
        values = (json.dumps(applied), applied.get('new_hash'), run_id)
        self.store.write(
            lambda conn: conn.execute(
                'UPDATE runs SET applied=1, undo=?, new_hash=? WHERE id=?', values
            )
        )
        return {'run_id': run_id, 'applied': True}

    def undo(self, brain: str, run_id: str) -> dict:
        run = self._owned_run(brain, run_id)
        if run['undone_at']:
            # A retry after the first answer got lost.
            return {'run_id': run_id, 'undone': True}
        if not run['applied']:
            raise ConflictError('nothing_to_undo')
        self.targets.undo(brain, json.loads(run['undo']))
        stamp = (self.clock(), run_id)
        self.store.write(lambda conn: conn.execute('UPDATE runs SET undone_at=? WHERE id=?', stamp))
        return {'run_id': run_id, 'undone': True}
