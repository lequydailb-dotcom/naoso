"""
Recurring loops: many configured loops, executed strictly one at a time.

Where things live:
  - A loop is a markdown file in the vault, <vault>/Naota/loops/<slug>.md. Its YAML
    frontmatter holds the settings (name, enabled, goal, mode, interval_min, workspace,
    tools_profile, quiet_hours, max_runs_per_day, ...). With goal=custom the body is the task
    the loop performs every round; for the other goals the body is only a note. The owner, a
    chat turn or Studio may all edit that file.
  - Runtime state belongs to the server and sits apart, in <vault>/Naota/loop-state.json,
    keyed by slug: last_run, last_summary, last_status, runs_today, day, fail_streak,
    auto_paused_reason. It is never written into the frontmatter, so a file the owner has
    open in Obsidian is not rewritten under them.

Scheduling: one global lock, so only one round runs on the whole server. Each tick picks
at most one loop: enabled, outside its quiet hours, under its daily cap, not auto-paused, and
the one furthest past its due time.

Self-protection: three failed rounds in a row (engine error or a failed independent check)
set auto_paused_reason in the state file (the .md stays untouched), log it and tell the
admins when deps.notify is wired. Switching the loop back on or pressing Run now clears it.

Each round keeps the original shape: wake on schedule, do exactly one concrete thing, have
an independent read-only run check it (assuming the result is wrong), log to Naota/loop-log/.

Tool profiles:
  - "vault-safe" (default): file tools plus the MCP servers Naota manages (POS, ads,
    calendar, ...), so a loop can read real data. cwd is the vault; Bash, WebFetch,
    WebSearch and Task stay outside the allowlist. At the two light levels (suggest/auto)
    outside actions through MCP are stopped three ways: the per-server deny list that
    apply_mcp turns into --disallowedTools, a plain statement in the prompt, and the
    read-only tool set of suggest; the independent check also fails a round that wrote to
    the outside world. Full access, the default, has none of those three.
  - "code" (advanced, only through the .md file): opens Bash/WebFetch/WebSearch with
    cwd = workspace but still zero MCP. If no empty MCP config can be made the round is
    refused (fail closed). The check then also wants a small diff and a clean
    py_compile / node --check.

Permission levels (mode), picked by the owner in the UI:
  - "full" (default): no allowlist, every tool and every MCP except per-server deny lists.
    The loop acts for real (orders, ads, messages, posts) without asking again; the check
    only asks whether it stayed inside its task and never fails a round for writing. The
    old rule against automating money, orders, posting and customer messages was dropped,
    which is why the default moved from suggest to full and the UI risk prompts went away.
  - "auto": lighter, chosen by the owner. File tools may write and MCP may be read; the hub
    blocks outside actions (allowlist, prompt and a failing check).
  - "suggest": lightest. Read-only tools (MCP reads included), nothing is written.

Backward compatibility: the old /loop/* endpoints are shims onto the legacy loop
"vong-lap-goc", migrated once from loop_config.json (custom_goal goes whole into the body
and the json is kept). read_config()/write_config() keep the signatures main.py's shims
(_read_loop_config/_write_loop_config) rely on; Telegram still reads "brain" from there.

The module never imports main.py: main hands its helpers in through LoopDeps via register().
"""

from __future__ import annotations

import localefmt  # configured timezone instead of a hard-coded UTC+7
import asyncio
import contextlib
import sys
import json
import kept
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

import yaml
import fastyaml
from fastapi import APIRouter, Form, Query

from claude_cli import claude_engine, cancel_all, _empty_mcp_file
import aux_engine  # background engine follows the auxiliary model the owner picked
import job_scorecard
import turn_context
import verify_rubric  # the six criteria every independent check uses (after Harness2)
import memory_control  # background writers are not stamped with a chat source
import channel_context  # strips NAOTA_* blocks before a plain-text channel sees the report

LEGACY_SLUG = 'vong-lap-goc'
# Written into loop_config.json itself once the migration has happened. While it is there
# the legacy loop is never rebuilt, even after the owner deleted it (see ensure_migrated).
MIGRATED_KEY = 'loops_migrated'
GOALS = ('business', 'brain', 'product', 'custom')
# How much of the earlier rounds the next round gets to see (_previous_rounds_block).
PREV_ROUNDS_MAX = 5
PREV_ROUND_CHARS = 600
PREV_ROUNDS_TOTAL_CHARS = 2000

_MODES = ('suggest', 'auto', 'full')
_WRITING_MODES = ('auto', 'full')
_TRUTHY_FORM = ('1', 'true', 'True', 'on')
_NO_ACCESS_TOOLS = ['Bash', 'WebFetch', 'WebSearch', 'Task']

# Told to loops the owner put on a light level (suggest/auto). The hub refuses outside
# actions there, so the model hears it up front instead of trying and failing. Not a
# general safety rule any more: loops default to full (module docstring).
_LIGHT_LEVEL_NOTE = (
    'MỨC QUYỀN CỦA LOOP NÀY LÀ MỨC NHẸ (chủ tự chọn): bạn dùng MCP để ĐỌC dữ liệu thật (POS, '
    'quảng cáo, lịch, analytics...) phục vụ nhiệm vụ. Các tool hành động ra ngoài (tạo/sửa '
    'đơn, bật/tắt quảng cáo, thanh toán, gửi tin nhắn/email, đăng bài) bị hub chặn ở mức này, '
    'nên đừng gọi chúng: việc nào cần hành động thì ghi thành NHÁP trong vault và nêu rõ để '
    'chủ nâng mức quyền của loop nếu muốn nó tự làm.\n'
)

# Full access (mode="full", the default): real outside actions through MCP, no second ask.
_FULL_LEVEL_NOTE = (
    'CHẾ ĐỘ TOÀN QUYỀN: Bạn được DÙNG MỌI công cụ và MCP để HOÀN THÀNH nhiệm vụ, KỂ CẢ hành '
    'động THẬT ra bên ngoài (tạo/sửa đơn, chạy/sửa quảng cáo, gửi tin nhắn/email, đăng bài, '
    'thao tác file). Không có ai ngồi cạnh để duyệt: làm được thì làm rồi thuật lại đã làm '
    'gì. Hành động thật không hoàn tác được, nên chỉ làm ĐÚNG phạm vi nhiệm vụ được giao, '
    'không làm quá, không đụng thứ ngoài ý định của chủ.\n'
)

_CODE_SCOPE_NOTE = (
    'PHẠM VI: profile code không có MCP. Chỉ thao tác file trong workspace được giao.\n'
)

_LEGACY_LOOP_NAME = 'Vòng lặp tự cải thiện'
_ERROR_PREFIX = 'Lỗi:'


def _local_now() -> datetime:
    return localefmt.now()


def _today_str() -> str:
    return _local_now().strftime('%Y-%m-%d')


def _slugify(text: str) -> str:
    """Accent-free ASCII slug, e.g. 'Vòng lặp Hermes' -> 'vong-lap-hermes' (local copy, no main import)."""
    folded = unicodedata.normalize('NFD', (text or '').lower().replace('đ', 'd'))
    bare = ''.join(ch for ch in folded if unicodedata.category(ch) != 'Mn')
    dashed = re.sub(r'[^a-z0-9]+', '-', bare).strip('-')
    return dashed[:60] or 'loop'


def _lock_down(cli):
    """vault-safe fallback with no MCP hook: zero MCP (empty file, strict) and no Bash/Web/Task.

    Restricting allowed_tools alone used to leave the ambient MCP servers visible to the loop.
    """
    empty_cfg = _empty_mcp_file()
    if empty_cfg:
        cli.mcp_config = empty_cfg
        cli.mcp_strict = True
    cli.disallowed_tools = list(_NO_ACCESS_TOOLS)
    return cli


# Frontmatter layout: ---\n<yaml>\n---\n<body>
_FM_RE = re.compile(r'^---\s*\n(.*?)\n---\s*\n?(.*)$', re.DOTALL)
_QUIET_SPEC = re.compile(r'^\s*(\d{1,2})\s*-\s*(\d{1,2})\s*$')


def _quiet_at(spec: str, hour: int) -> bool:
    """'23-07' means silent from 23h to 7h local time. Bad, empty or equal bounds: never silent."""
    found = _QUIET_SPEC.match(spec or '')
    if found is None:
        return False
    start, end = (int(part) % 24 for part in found.groups())
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def _takes_keyword(fn, name: str) -> bool:
    """Whether `fn` accepts keyword `name` (or **kwargs), so report hooks can grow without breaking fakes."""
    import inspect

    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.kind is p.VAR_KEYWORD or p.name == name for p in params)


def _int_at_least(raw, floor: int, fallback: int) -> int:
    try:
        return max(floor, int(raw))
    except (TypeError, ValueError):
        return fallback


def _text_field(fm: dict, key: str, default: str = '') -> str:
    return str(fm.get(key, default) or '').strip()


@dataclass
class LoopDeps:
    """Helpers main.py injects, so this module never has to import it."""

    build_system_prompt: Callable[[str], str]
    brain_root: Callable[[str], str]
    aux_model: Callable[[], Optional[str]]
    atomic_write_text: Callable[[Any, str], None]
    project_root: Path
    state_dir: Path
    safe_tools: List[str]
    readonly_tools: List[str]
    # async notify(text): broadcast to every admin, used when a loop pauses itself.
    notify: Optional[Callable] = None
    # async report(owner_chat, text, *, quiet=False): tell whoever asked for the loop after
    # each round. quiet drops the bell and the push for a clean round; the message still
    # reaches the channel and the inbox.
    report: Optional[Callable] = None
    # apply_mcp(cli): attach the MCP servers Naota manages (config, strict, deny list).
    apply_mcp: Optional[Callable] = None
    # () -> ["mcp__<server>", ...] appended to the allowlist so those tools are callable.
    mcp_allow_patterns: Optional[Callable] = None
    # Swaps the background engine for the auxiliary model the owner chose (Claude, Codex,
    # a cheap API). None keeps Claude; minimal test deps leave it out.
    aux_swap: Optional[Callable] = None
    # (source, ref, brain=, title=, error=, request=, chat=) -> files a broken run with
    # Naota Core (incident_desk.py); chat= is the loop's owner_chat, where the job came from.
    incident_hook: Optional[Callable] = None
    # A loop made in a partner chat (`agent:` in its frontmatter) runs as that assistant.
    # build_agent_prompt(brain, slug) -> system prompt; raises when the assistant is gone,
    # and the loop then runs as Naota. finish_agent_run(brain, slug, task, output) -> output
    # without its NAOTA_LESSON lines (those go to the assistant's memory).
    build_agent_prompt: Optional[Callable[[str, str], str]] = None
    finish_agent_run: Optional[Callable[[str, str, str, str], str]] = None
    # ...on that assistant's own model and effort, like a Kanban job handed to it.
    # agent_job_spec(brain, slug) -> {provider, model, reasoning} or None for the background
    # model; aux_swap_spec(cli, mode, tag, spec) -> the background chain with that spec as
    # its first link. The verification run always stays on the background model.
    agent_job_spec: Optional[Callable[[str, str], Optional[dict]]] = None
    aux_swap_spec: Optional[Callable] = None


_ASSISTANT_SLUG = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}')


def _clean_assistant_slug(value) -> str:
    """Assistant slug from a loop file (agents/<slug>.md), or '': a bare file name, never a path."""
    candidate = str(value or '').strip()
    if '..' in candidate or not _ASSISTANT_SLUG.fullmatch(candidate):
        return ''
    return candidate


def _legacy_loop_shell() -> dict:
    return {
        'slug': LEGACY_SLUG,
        'name': _LEGACY_LOOP_NAME,
        'workspace': 'vault',
        'tools_profile': 'vault-safe',
        'quiet_hours': '',
        'max_runs_per_day': 0,
        'body': '',
    }


class LoopFeature:
    def __init__(self, deps: LoopDeps):
        self.deps = deps
        # The old loop_config.json stays where it was: migration source, home of the legacy
        # "brain" field Telegram reads, and the list of brains the scheduler walks.
        self.config_path = Path(deps.state_dir) / 'loop_config.json'
        self.legacy_defaults = {
            'enabled': False,
            'brain': 'brain',
            'mode': 'full',
            'goal': 'business',
            'custom_goal': '',
            'interval_min': 60,
            'last_run': 0.0,
            'last_summary': '',
            'last_status': '',
        }
        self.lock = asyncio.Lock()  # one round at a time across the whole server
        self._background_runs: set = set()  # rounds started by tick (see _start_background)
        self._running: Optional[Tuple[str, str]] = None  # (resolved brain root, slug)
        self._running_since = 0.0  # start of that round; the Office page shows it live
        self._migrated = False
        self.router = self._build_router()

    # ---------------- legacy loop_config.json (signatures kept for main.py) ----------------

    def _load_legacy_file(self) -> dict:
        merged = dict(self.legacy_defaults)
        with contextlib.suppress(Exception):
            if self.config_path.exists():
                merged.update(json.loads(self.config_path.read_text(encoding='utf-8')))
        return merged

    def _save_legacy_file(self, cfg: dict) -> None:
        self.deps.atomic_write_text(self.config_path, json.dumps(cfg, ensure_ascii=False, indent=2))

    @staticmethod
    def _worth_migrating(cfg: dict) -> bool:
        """Does the old config hold anything real? register_brain() also writes that file just
        to remember brains, so the file existing does not mean an old loop is waiting."""
        if str(cfg.get('custom_goal') or '').strip() or cfg.get('enabled'):
            return True
        return float(cfg.get('last_run') or 0) > 0

    def read_config(self) -> dict:
        """The legacy shape (Telegram reads 'brain', the old /loop/config reads all of it), with
        the loop fields overlaid live from the vong-lap-goc loop."""
        cfg = self._load_legacy_file()
        with contextlib.suppress(Exception):
            brain = cfg.get('brain') or 'brain'
            legacy = self.get_loop(brain, LEGACY_SLUG)
            if legacy:
                runtime = self.read_state(brain).get(LEGACY_SLUG, {})
                cfg['enabled'] = legacy['enabled']
                cfg['mode'] = legacy['mode']
                cfg['goal'] = legacy['goal']
                cfg['interval_min'] = legacy['interval_min']
                cfg['custom_goal'] = legacy['body']
                cfg['last_run'] = float(runtime.get('last_run', 0))
                cfg['last_summary'] = runtime.get('last_summary', '')
                cfg['last_status'] = runtime.get('last_status', '')
        return cfg

    def write_config(self, cfg: dict) -> None:
        """Legacy write: store the old json (backup, keeps 'brain'), then copy the loop fields
        into vong-lap-goc.md so the two never disagree."""
        try:
            self._save_legacy_file(cfg)
        except Exception as exc:
            print(f'[loop config write] {exc}', file=sys.stderr)
        try:
            brain = cfg.get('brain') or 'brain'
            self.ensure_migrated()
            current = self.get_loop(brain, LEGACY_SLUG)
            # The owner deleted the legacy loop and this write carries nothing: do not bring
            # back an empty loop. Only an old client that really enables it or sends content may.
            if current is None:
                if not self._worth_migrating(cfg):
                    return
                current = _legacy_loop_shell()
            current['enabled'] = bool(cfg.get('enabled'))
            current['mode'] = cfg.get('mode', 'full')
            current['goal'] = cfg.get('goal', 'business')
            current['interval_min'] = max(5, int(cfg.get('interval_min', 60) or 60))
            current['body'] = cfg.get('custom_goal', current.get('body', ''))
            self.save_loop(brain, current)
        except Exception as exc:
            print(f'[loop legacy sync] {exc}', file=sys.stderr)

    def _mirror_legacy_state(self, patch: dict) -> None:
        """After a legacy round, keep last_* in the old json in step (a coherent backup)."""
        with contextlib.suppress(Exception):
            cfg = self._load_legacy_file()
            for key in ('last_run', 'last_summary', 'last_status'):
                if key in patch:
                    cfg[key] = patch[key]
            self._save_legacy_file(cfg)

    # ---------------- loop definitions: Naota/loops/<slug>.md ----------------

    def _loops_dir(self, brain: str) -> Path:
        return Path(self.deps.brain_root(brain)) / 'Naota' / 'loops'

    def _loop_path(self, brain: str, slug: str) -> Optional[Path]:
        """The file for any slug, even a Vietnamese stem the owner typed, but only if it sits
        directly in Naota/loops ('../' is refused). None means the slug is not acceptable."""
        folder = self._loops_dir(brain)
        candidate = folder / f'{slug}.md'
        try:
            inside = candidate.resolve().parent == folder.resolve()
        except Exception:
            return None
        return candidate if inside else None

    def _state_file(self, brain: str) -> Path:
        return Path(self.deps.brain_root(brain)) / 'Naota' / 'loop-state.json'

    def _norm_loop(self, fm: dict, body: str, stem: str) -> dict:
        # Never touches self: callers may pass None for it.
        #
        # The goal defaults to 'custom' (the body is what each round does), the simple format
        # CLAUDE.md teaches and what both creation paths write (the naota_schedule plugin
        # forces goal: custom, the /loops form defaults to it). Falling back to 'business'
        # used to throw the body away and only feed MCP numbers, so a hand-written loop with
        # no goal line ran the wrong job (a "take your pills" reminder went reading the POS).
        # 'business' now has to be asked for explicitly.
        goal = str(fm.get('goal', 'custom') or 'custom').strip().lower()
        mode = str(fm.get('mode', 'full') or '').strip().lower()
        profile = _text_field(fm, 'tools_profile').lower()
        # notify is on unless the file clearly turns it off.
        notify_flag = str(fm.get('notify', True)).strip().lower()
        # ambient_mcp is opt-in: the loop sees the machine's own connectors again (claude.ai
        # Gmail/Drive/calendar), like the old Popen engine did. Off by default so a clean fork
        # never exposes anyone's connections. On means the ungated branch that loads the
        # machine's settings; Bash/Web/Task stay blocked.
        ambient_flag = str(fm.get('ambient_mcp', False)).strip().lower()
        return {
            # The identity is the FILE NAME; a slug in the frontmatter is only for display.
            'slug': stem,
            'name': str(fm.get('name') or stem),
            'enabled': bool(fm.get('enabled', False)),
            'goal': goal if goal in GOALS else 'custom',
            'mode': mode if mode in _MODES else 'full',
            'interval_min': _int_at_least(fm.get('interval_min', 60), 5, 60),
            'workspace': _text_field(fm, 'workspace', 'vault') or 'vault',
            'tools_profile': 'code' if profile == 'code' else 'vault-safe',
            'quiet_hours': _text_field(fm, 'quiet_hours'),
            'max_runs_per_day': _int_at_least(fm.get('max_runs_per_day', 0), 0, 0),
            # chat_id of whoever asked for the loop, so reports reach them ('' = web).
            'owner_chat': _text_field(fm, 'owner_chat'),
            # chatbot whose turn made the loop ('' = the owner or Naota Core), for the Tasks page.
            'bot_id': _text_field(fm, 'bot_id'),
            # Partners-page assistant the loop runs as ('' = Naota), set by a partner chat.
            'agent': _clean_assistant_slug(fm.get('agent', '')),
            'notify': notify_flag not in ('false', '0', 'no', 'off', ''),
            'ambient_mcp': ambient_flag in ('true', '1', 'yes', 'on'),
            'updated': str(fm.get('updated', '') or ''),
            'body': (body or '').strip(),
        }

    def list_loops(self, brain: str) -> List[dict]:
        """Every loop of a brain. A broken file is skipped with a note on stderr, never fatal."""
        folder = self._loops_dir(brain)
        if not folder.is_dir():
            return []
        loops: List[dict] = []
        for path in sorted(folder.glob('*.md')):
            try:
                parts = _FM_RE.match(path.read_text(encoding='utf-8'))
                if parts is None:
                    print(f'[loops] skipped {path.name}: no frontmatter', file=sys.stderr)
                    continue
                meta = fastyaml.safe_load(parts.group(1))
                if not isinstance(meta, dict):
                    print(
                        f'[loops] skipped {path.name}: frontmatter is not a mapping',
                        file=sys.stderr,
                    )
                    continue
                loops.append(self._norm_loop(meta, parts.group(2), path.stem))
            except Exception as exc:
                print(f'[loops] skipped {path.name}: {type(exc).__name__}: {exc}', file=sys.stderr)
        return loops

    def get_loop(self, brain: str, slug: str) -> Optional[dict]:
        return next((item for item in self.list_loops(brain) if item['slug'] == slug), None)

    def save_loop(self, brain: str, loop: dict) -> dict:
        """Write the definition file; the server renders the frontmatter so its layout is stable.

        The identity is the file name: a slug naming a file that exists (a free-form or
        Vietnamese stem from Obsidian included) overwrites that very file, and only a new loop
        gets a fresh ASCII slug. Otherwise toggling or editing such a loop would fork an ASCII
        copy while the original kept running.
        """
        requested = str(loop.get('slug') or loop.get('name') or 'loop').strip()
        existing = self._loop_path(brain, requested)
        slug = requested if existing is not None and existing.exists() else _slugify(requested)
        clean = self._norm_loop({**loop, 'slug': slug}, loop.get('body', ''), slug)
        header = {
            'type': 'loop',
            'name': clean['name'],
            'slug': clean['slug'],
            'enabled': bool(clean['enabled']),
            'goal': clean['goal'],
            'mode': clean['mode'],
            'interval_min': int(clean['interval_min']),
            'workspace': clean['workspace'],
            'tools_profile': clean['tools_profile'],
            'quiet_hours': clean['quiet_hours'],
            'max_runs_per_day': int(clean['max_runs_per_day']),
            'owner_chat': clean.get('owner_chat', ''),
            'notify': bool(clean.get('notify', True)),
            'updated': _today_str(),
        }
        # Optional keys are written only when set, so a default loop file stays plain.
        if clean.get('ambient_mcp'):
            header['ambient_mcp'] = True
        for key in ('bot_id', 'agent'):  # which chatbot made it / which assistant it runs as
            if clean.get(key):
                header[key] = clean[key]
        rendered = yaml.safe_dump(
            header, allow_unicode=True, sort_keys=False, default_flow_style=False, width=1000
        ).strip()
        folder = self._loops_dir(brain)
        folder.mkdir(parents=True, exist_ok=True)
        # Old textareas and configs sent CRLF; the .md file is plain LF.
        text = clean['body'].replace('\r\n', '\n')
        self.deps.atomic_write_text(folder / f'{slug}.md', f'---\n{rendered}\n---\n\n{text}\n')
        return clean

    def delete_loop(self, brain: str, slug: str) -> bool:
        target = self._loop_path(brain, slug)  # only a file directly inside loops/
        if target is None or not target.exists():
            return False
        target.unlink()
        state = self.read_state(brain)
        if slug in state:
            del state[slug]
            self._store_state(brain, state)
        return True

    def move_loop(self, from_brain: str, to_brain: str, slug: str) -> dict:
        """Move one loop file to another brain, same file name, same bytes, same runtime state.

        The bytes are copied as they are, not re-rendered through save_loop, which would drop
        any extra frontmatter the owner added in Obsidian. The file name is the identity, so a
        target that already has that slug is refused rather than overwritten. Returns
        {"ok": bool, "error": str}.
        """

        def refuse(vi: str, en: str) -> dict:
            return {'ok': False, 'error': localefmt.chu(vi, en)}

        source = self._loop_path(from_brain, slug)
        if source is None or not source.exists():
            return refuse('không thấy việc ở brain nguồn', 'job not found in the source brain')
        target = self._loop_path(to_brain, slug)
        if target is None:
            return refuse('tên việc không hợp lệ', 'invalid job name')
        try:
            source_root = str(Path(self.deps.brain_root(from_brain)).resolve())
            target_root = str(Path(self.deps.brain_root(to_brain)).resolve())
        except Exception:
            return refuse('brain không hợp lệ', 'invalid brain')
        if source_root == target_root:
            return refuse('brain nguồn và đích trùng nhau', 'source and target brain are the same')
        # Never pull the file out from under the round that is running it.
        if self._running and self._running == (source_root, slug):
            return refuse('việc đang chạy, thử lại sau', 'job is running, try again later')
        if target.exists():
            return refuse(
                f"brain đích đã có việc '{slug}' - đổi tên hoặc xoá bên đó trước",
                f"the target brain already has a job '{slug}' - rename or delete it there first",
            )
        try:
            content = source.read_text(encoding='utf-8')
            target.parent.mkdir(parents=True, exist_ok=True)
            # Target first: a power cut in between leaves the source intact.
            self.deps.atomic_write_text(target, content)
        except Exception as exc:
            why = f'{type(exc).__name__}: {exc}'
            return refuse(f'ghi file đích lỗi: {why}', f'could not write the target file: {why}')
        # Carry last_run/runs_today/fail_streak along so the target does not fire right away.
        # The state is disposable: if this fails the target simply starts like a new loop.
        with contextlib.suppress(Exception):
            carried = self.read_state(from_brain).get(slug)
            if carried is not None:
                target_state = self.read_state(to_brain)
                target_state[slug] = carried
                self._store_state(to_brain, target_state)
        self.delete_loop(from_brain, slug)  # source file and its state entry go last
        self.register_brain(to_brain)
        return {'ok': True}

    # ---------------- runtime state: Naota/loop-state.json ----------------

    def read_state(self, brain: str) -> dict:
        with contextlib.suppress(Exception):
            path = self._state_file(brain)
            if path.exists():
                data = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(data, dict):
                    return data
        return {}

    def _store_state(self, brain: str, state: dict) -> None:
        try:
            payload = json.dumps(state, ensure_ascii=False, indent=2)
            self.deps.atomic_write_text(self._state_file(brain), payload)
        except Exception as exc:
            print(f'[loop state write] {exc}', file=sys.stderr)

    def _update_state(self, brain: str, slug: str, **patch) -> dict:
        state = self.read_state(brain)
        entry = state.setdefault(slug, {})
        entry.update(patch)
        self._store_state(brain, state)
        return entry

    # ---------------- one-time migration from loop_config.json ----------------

    def _stamp_migrated(self, cfg: dict) -> None:
        """Record in loop_config.json that the migration is done, for good."""
        try:
            cfg[MIGRATED_KEY] = True
            self._save_legacy_file(cfg)
        except Exception as exc:
            print(f'[loops migrate mark] {exc}', file=sys.stderr)

    def ensure_migrated(self) -> None:
        """Idempotent. When loop_config.json still holds a real old loop, write vong-lap-goc.md
        from it (goal, mode, interval and enabled kept, the whole custom_goal as the body so
        the Hermes procedure survives). The old json is kept as a backup.

        Two guards stop the loop from coming back after the owner deleted it:
          1. MIGRATED_KEY is stamped after the first pass. The old test was "the loops folder
             has no .md yet", which is true again once the last loop is deleted, so it grew
             back on every restart.
          2. An empty config has nothing to migrate. register_brain() creates the file only to
             remember brains for the scheduler, so even a fresh install has one, and the old
             code planted a blank "Vòng lặp tự cải thiện" on every fork.
        """
        if self._migrated:
            return
        self._migrated = True
        try:
            if not self.config_path.exists():
                return
            cfg = self._load_legacy_file()
            if cfg.get(MIGRATED_KEY):
                return
            if self._migrate_into_vault(cfg):
                print(
                    f'[loops] migrated loop_config.json -> Naota/loops/{LEGACY_SLUG}.md',
                    file=sys.stderr,
                )
            self._stamp_migrated(cfg)
        except Exception as exc:
            print(f'[loops migrate] {type(exc).__name__}: {exc}', file=sys.stderr)

    def _migrate_into_vault(self, cfg: dict) -> bool:
        """Write the legacy loop if there is an honest place for it; True when it was written."""
        if not self._worth_migrating(cfg):
            return False
        brain = cfg.get('brain') or 'brain'
        # The vault named in the config is gone from this machine (new machine, cleaned disk,
        # fork elsewhere). Migrating anyway would land the loop in the DEFAULT brain through
        # brain_root(): the stray loop people kept deleting from Brain Default.
        if brain != 'brain' and not Path(brain).is_dir():
            print(
                f"[loops] migration skipped: old vault '{brain}' is not on this machine",
                file=sys.stderr,
            )
            return False
        folder = self._loops_dir(brain)
        if folder.is_dir() and any(folder.glob('*.md')):
            return False
        definition = _legacy_loop_shell()
        definition['enabled'] = bool(cfg.get('enabled'))
        definition['goal'] = cfg.get('goal', 'business')
        definition['mode'] = cfg.get('mode', 'full')
        definition['interval_min'] = cfg.get('interval_min', 60)
        definition['body'] = cfg.get('custom_goal', '')
        self.save_loop(brain, definition)
        self._update_state(
            brain,
            LEGACY_SLUG,
            last_run=float(cfg.get('last_run', 0) or 0),
            last_summary=cfg.get('last_summary', ''),
            last_status=cfg.get('last_status', ''),
            runs_today=0,
            day='',
            fail_streak=0,
            auto_paused_reason='',
        )
        return True

    # ---------------- scheduling ----------------

    def scheduler_brains(self) -> List[str]:
        """Brains the scheduler walks: the legacy brain, brains registered when a loop was made
        or toggled elsewhere, and the default brain, deduplicated by resolved root."""
        cfg = self._load_legacy_file()
        candidates = [*(cfg.get('brains') or []), cfg.get('brain') or 'brain', 'brain']
        picked: List[str] = []
        roots: set = set()
        for name in candidates:
            try:
                # Cached resolution, safe on the event loop (kept.py).
                root = kept.resolved(self.deps.brain_root(name))
            except Exception:
                continue
            if root not in roots:
                roots.add(root)
                picked.append(name)
        return picked

    def register_brain(self, brain: str) -> None:
        """Remember a brain that has loops so the scheduler visits it (create, toggle, run now)."""
        with contextlib.suppress(Exception):
            root = str(Path(self.deps.brain_root(brain)).resolve())
            cfg = self._load_legacy_file()
            visited = {
                str(Path(self.deps.brain_root(name)).resolve()) for name in self.scheduler_brains()
            }
            if root not in visited:
                cfg['brains'] = [*(cfg.get('brains') or []), brain]
                self._save_legacy_file(cfg)

    def _overdue_seconds(
        self, loop: dict, entry: dict, now_ts: float, hour: int
    ) -> Optional[float]:
        """None when the loop may not run now; otherwise how many seconds past due it is (>= 0)."""
        if not loop['enabled'] or entry.get('auto_paused_reason'):
            return None
        if _quiet_at(loop['quiet_hours'], hour):
            return None
        cap = loop['max_runs_per_day']
        if cap > 0 and self._runs_today(entry) >= cap:
            return None
        late = now_ts - float(entry.get('last_run', 0)) - loop['interval_min'] * 60
        return None if late < 0 else late

    @staticmethod
    def _runs_today(entry: dict) -> int:
        return int(entry.get('runs_today', 0)) if entry.get('day') == _today_str() else 0

    def _most_overdue(self) -> Optional[Tuple[str, dict]]:
        now_ts, hour = time.time(), _local_now().hour
        winner: Optional[Tuple[str, dict]] = None
        worst = -1.0
        for brain in self.scheduler_brains():
            try:
                loops = self.list_loops(brain)
                if not loops:
                    continue
                state = self.read_state(brain)
            except Exception:
                continue
            for loop in loops:
                late = self._overdue_seconds(loop, state.get(loop['slug'], {}), now_ts, hour)
                if late is not None and (winner is None or late > worst):
                    winner, worst = (brain, loop), late
        return winner

    async def tick(self) -> None:
        """Called every ~30 s by the scheduler: start at most one loop, the most overdue."""
        self.ensure_migrated()
        if self.lock.locked():
            return
        due = self._most_overdue()
        if due is None:
            return
        # In the background: a round with its check can take 20-30 minutes, and awaiting it
        # here would hold the whole scheduler (7am reminders, Kanban). run_cycle's lock still
        # keeps one round at a time; the next tick sees it busy and moves on.
        brain, loop = due
        self._start_background(brain, loop['slug'], 'scheduled')

    async def run_due(self, reason: str = 'scheduled') -> dict:
        """main.py's run_loop_cycle shim: run the most overdue loop, if any."""
        self.ensure_migrated()
        if self.lock.locked():
            return {
                'ok': False,
                'error': localefmt.chu('Đang chạy một vòng khác', 'Another cycle is running'),
            }
        due = self._most_overdue()
        if due is None:
            return {
                'ok': True,
                'summary': localefmt.chu('Không có loop nào đến hạn.', 'No loop is due.'),
            }
        brain, loop = due
        return await self.run_cycle(brain, loop['slug'], reason)

    # ---------------- round log: Naota/loop-log/<day>.md ----------------

    def _log_folder(self, brain: str) -> Path:
        return Path(self.deps.brain_root(brain)) / 'Naota' / 'loop-log'

    def _append_log(self, brain: str, title: str, body: str) -> None:
        try:
            folder = self._log_folder(brain)
            folder.mkdir(parents=True, exist_ok=True)
            stamp = _local_now()
            day_file = folder / f'{stamp:%Y-%m-%d}.md'
            with open(day_file, 'a', encoding='utf-8') as handle:
                handle.write(f'\n## [{stamp:%Y-%m-%d %H:%M}] {title}\n{body}\n')
        except Exception as exc:
            print(f'[loop log] {exc}', file=sys.stderr)

    def _log_entries(self, brain: str, slug: str = '', limit: int = 10) -> List[str]:
        """Log entries, newest first, optionally only one loop's.

        Files are read newest first; inside a file new entries are appended at the bottom, so
        each file's entries are reversed. Reading goes on until `limit` entries are collected
        (the dashboard pages through them), not a fixed number of files.
        """
        folder = self._log_folder(brain)
        if not folder.is_dir():
            return []
        collected: List[str] = []
        # Entries written since multi-loop start "] <slug> · loop (...)"; older ones carry no slug.
        marker = f'] {slug} · ' if slug else ''
        for day_file in sorted(folder.glob('*.md'), reverse=True):
            if len(collected) >= limit:
                break
            try:
                text = day_file.read_text(encoding='utf-8')
            except Exception:
                continue
            in_file = []
            for piece in re.split(r'(?=^## \[)', text, flags=re.MULTILINE):
                piece = piece.strip()
                if not piece.startswith('## ['):
                    continue
                if marker and marker not in piece.split('\n', 1)[0]:
                    continue
                in_file.append(piece)
            in_file.reverse()
            collected += in_file
        return collected[:limit]

    def _previous_rounds_block(self, brain: str, slug: str) -> str:
        """A short digest of this loop's earlier rounds, appended to the next round's prompt.

        Every round starts a fresh isolated session, so a loop told "suggest one new page, do
        not repeat earlier rounds" could not know what it had said before: two manual runs a
        minute apart proposed the same wiki page, and the model admitted it found no record of
        earlier rounds. Those rounds are already in Naota/loop-log/ (the Recurring work page
        reads the same entries), so the digest comes from there, with last_summary from the
        state file when the log is missing. Bounded by PREV_ROUNDS_MAX entries of at most
        PREV_ROUND_CHARS each and PREV_ROUNDS_TOTAL_CHARS overall. Failed rounds are left out:
        an error line says nothing about what was already suggested or done.
        """
        try:
            candidates = self._log_entries(brain, slug, PREV_ROUNDS_MAX * 3)
        except Exception:
            candidates = []
        rounds: List[str] = []
        size = 0
        for entry in candidates:
            heading, _, text = entry.partition('\n')
            text = text.strip()
            if not text or text.startswith(_ERROR_PREFIX):
                continue
            when = re.match(r'## \[([^\]]+)\]', heading)
            if len(text) > PREV_ROUND_CHARS:
                text = text[:PREV_ROUND_CHARS].rstrip() + ' [...]'
            section = f'### Vòng {when.group(1) if when else ""}\n{text}'
            if size + len(section) > PREV_ROUNDS_TOTAL_CHARS:
                break
            rounds.append(section)
            size += len(section)
            if len(rounds) == PREV_ROUNDS_MAX:
                break
        if not rounds:
            entry = self.read_state(brain).get(slug) or {}
            last = str(entry.get('last_summary') or '').strip()
            usable = last and not last.startswith(_ERROR_PREFIX)
            if usable and entry.get('last_status') != 'no-data':
                rounds.append('### Vòng gần nhất\n' + last[:PREV_ROUND_CHARS])
        if not rounds:
            return (
                '\n\nNHẬT KÝ CÁC VÒNG TRƯỚC: chưa có vòng nào của loop này được ghi lại, '
                'đây là vòng đầu tiên.\n'
            )
        intro = (
            '\n\nNHẬT KÝ CÁC VÒNG TRƯỚC CỦA LOOP NÀY (mới nhất trước, đã rút gọn). Đây là '
            'kết quả THẬT của các vòng đã chạy: nếu nhiệm vụ bảo không lặp lại thì KHÔNG đề '
            'xuất hay làm lại đúng thứ đã có dưới đây, chọn cái khác.\n'
        )
        return intro + '\n\n'.join(rounds) + '\n'

    # ---------------- one round (the original four-step frame) ----------------

    async def _build_prompt(self, loop: dict) -> Tuple[str, str]:
        """(prompt, skip_reason); a non-empty skip_reason skips this round."""
        writes = loop['mode'] in _WRITING_MODES  # auto/full may write, suggest only reads
        if loop['tools_profile'] == 'code':
            scope = _CODE_SCOPE_NOTE
        elif loop['mode'] == 'full':
            scope = _FULL_LEVEL_NOTE
        else:
            scope = _LIGHT_LEVEL_NOTE
        compose = {
            'business': _business_prompt,
            'product': _product_prompt,
            'custom': _custom_prompt,
        }.get(loop['goal'], _brain_prompt)
        return compose(loop, scope, writes), ''

    def _hook_mcp(self, cli, hub_mode: str, brain: str) -> None:
        # The hub learns the level through the X-Naota-Mode header. brain must be passed so
        # cli.naota_vault names the running brain: without it an in-process plugin (e.g.
        # naota_generate_image) cannot find its vault and falls back to Brain Default.
        try:
            self.deps.apply_mcp(cli, mode=hub_mode, brain=brain)
        except TypeError:
            self.deps.apply_mcp(cli)  # older deps (tests) take no mode

    def _base_tools(self, mode: str, for_verify: bool) -> list:
        if not for_verify and mode in _WRITING_MODES:
            return list(self.deps.safe_tools)
        return list(self.deps.readonly_tools)

    def _make_cli(
        self,
        loop: dict,
        cwd: str,
        sysprompt: Optional[str],
        for_verify: bool = False,
        brain: str = '',
        agent_spec: Optional[dict] = None,
    ):
        """Build the engine for one round, or for its check (for_verify, always read-only).

        - tools_profile 'code' (advanced, .md only): Bash/Web plus files, cwd = workspace,
          still zero MCP; refused (None) when no empty MCP file can be made.
        - mode 'full': no allowlist, so every tool and every MCP minus per-server deny lists.
        - ambient_mcp (opt-in at suggest/auto): the ungated engine that loads the machine's
          connectors, with Bash/Web/Task still blocked.
        - otherwise (the default for loops made from the form): file tools plus the MCP Naota
          manages, with 'mcp__<server>' patterns allowed so those tools are callable. The
          money/order safety rests on per-server deny lists, the prompt and suggest's tool set.
        `agent_spec` is the model and effort of the assistant the round runs as; never applied
        to the check, which stays on the background model.
        """
        mode = loop['mode']
        if loop['tools_profile'] == 'code':
            empty_cfg = _empty_mcp_file()
            if not empty_cfg:
                return None  # Bash with ambient MCP is too dangerous: refuse the round
            if for_verify:
                tools = self._base_tools(mode, True) + ['Bash']  # for py_compile / node --check
            else:
                tools = self._base_tools(mode, False) + ['Bash', 'WebFetch', 'WebSearch']
            cli = claude_engine(system_prompt=sysprompt, cwd=cwd, tag='loop', allowed_tools=tools)
            cli.mcp_config = empty_cfg
            cli.mcp_strict = True
            cli.disallowed_tools = ['Task']
            # The write-scope hook reads this level. Unset, a code loop at Full access counted
            # as "a whitelist with no level" and could not write under Naota/.
            cli.naota_mode = 'suggest' if for_verify else mode
        elif not for_verify and mode == 'full':
            # Ungated on purpose (MCP and Bash open). An empty allowlist is also what makes
            # claude_sdk_engine._mcp_servers load the in-process plugins. Without apply_mcp
            # (tests) it stays an ungated engine.
            cli = claude_engine(system_prompt=sysprompt, cwd=cwd, tag='loop', allowed_tools=None)
            if self.deps.apply_mcp:
                self._hook_mcp(cli, 'full', brain)
        elif not for_verify and loop.get('ambient_mcp'):
            # The owner opted in: the SDK engine loads setting_sources, so the machine's
            # connectors show up as with the old Popen engine. Money/order tools through the hub
            # still follow the level; connectors called directly rely on the prompt, a trade
            # the owner chose, never the default.
            cli = claude_engine(system_prompt=sysprompt, cwd=cwd, tag='loop', allowed_tools=None)
            if self.deps.apply_mcp:
                self._hook_mcp(cli, 'auto' if mode == 'auto' else 'suggest', brain)
            extra = [name for name in (cli.disallowed_tools or []) if name not in _NO_ACCESS_TOOLS]
            cli.disallowed_tools = list(_NO_ACCESS_TOOLS) + extra
        else:
            tools = self._base_tools(mode, for_verify)
            # MCP patterns join the allowlist so MCP tools are callable; Bash/Web/Task are not.
            if self.deps.mcp_allow_patterns:
                with contextlib.suppress(Exception):
                    tools += list(self.deps.mcp_allow_patterns() or [])
            cli = claude_engine(system_prompt=sysprompt, cwd=cwd, tag='loop', allowed_tools=tools)
            if self.deps.apply_mcp:
                # The hub enforces the level as a hard layer on top of allowlist and prompt:
                # suggest is read-only, auto blocks dangerous calls, the check counts as
                # suggest. This branch is gated, so in-process plugins do not load; brain is
                # passed anyway in case the allowlist ever opens plugin patterns.
                hub_mode = 'auto' if (mode == 'auto' and not for_verify) else 'suggest'
                self._hook_mcp(cli, hub_mode, brain)
            else:
                _lock_down(cli)  # no hook (unit tests): stay at zero MCP
        if agent_spec and not for_verify and self.deps.aux_swap_spec:
            # The assistant's own model and effort first, then the usual fallbacks.
            return self.deps.aux_swap_spec(cli, mode, 'loop', agent_spec)
        engine_mode = 'suggest' if for_verify else mode
        return aux_engine.apply(self.deps, cli, mode=engine_mode, tag='loop')

    async def _assistant_engine_spec(self, brain: str, slug: str) -> Optional[dict]:
        """{provider, model, reasoning} of the assistant a round runs as, None for the background model."""
        if not slug or not self.deps.agent_job_spec or not self.deps.aux_swap_spec:
            return None
        try:
            # It reads the assistant's file, so off the event loop like build_agent_prompt.
            spec = await asyncio.to_thread(self.deps.agent_job_spec, brain, slug)
        except Exception as exc:  # noqa: BLE001 - the round still runs, on the background model
            print(
                f"[loops] assistant '{slug}' model unreadable, background model: "
                f'{type(exc).__name__}: {exc}',
                file=sys.stderr,
            )
            return None
        if isinstance(spec, dict) and spec.get('provider'):
            return spec
        return None

    def _start_background(self, brain: str, slug: str, reason: str) -> None:
        async def guarded():
            try:
                await self.run_cycle(brain, slug, reason)
            except Exception as exc:
                print(
                    f'[loop] {slug} background round failed: {type(exc).__name__}: {exc}',
                    file=sys.stderr,
                )

        task = asyncio.get_running_loop().create_task(guarded())
        self._background_runs.add(task)
        task.add_done_callback(self._background_runs.discard)

    async def wait_background(self) -> None:
        """Wait for background rounds to finish (tests, server shutdown)."""
        while self._background_runs:
            await asyncio.gather(*list(self._background_runs), return_exceptions=True)

    async def run_cycle(self, brain: str, slug: str, reason: str = 'manual') -> dict:
        """One round of one loop: prompt by goal, isolated engine run, independent check at the
        writing levels, then log and state. Keeps the original frame."""
        if self.lock.locked():
            return {
                'ok': False,
                'error': localefmt.chu('Đang chạy một vòng khác', 'Another cycle is running'),
            }
        async with self.lock:
            loop = self.get_loop(brain, slug)
            if not loop:
                return {
                    'ok': False,
                    'error': localefmt.chu(
                        f"Không tìm thấy loop '{slug}'", f"Loop '{slug}' not found"
                    ),
                }
            vault = self.deps.brain_root(brain)
            self._running = (str(Path(vault).resolve()), slug)
            self._running_since = time.time()
            score_label = str(loop.get('name') or slug)[:80]
            try:
                # Memories this round writes are not stamped as coming from a chat open meanwhile.
                with memory_control.background_writer(
                    self.deps.brain_root(brain), loop.get('mode') or 'full'
                ):
                    # Scored per loop (job_scorecard.py): the check tells a model too weak for
                    # THIS loop apart from one that is enough.
                    with job_scorecard.run(f'loop:{slug}@{brain}', 'loop', score_label):
                        # Background work, never the owner's chat, even when Run now started it:
                        # owner-only tools such as the Mine tab look at the turn.
                        token = turn_context.bind(turn_context.make('loop'))
                        try:
                            return await self._run_cycle_inner(brain, slug, loop, reason)
                        finally:
                            turn_context.reset(token)
            finally:
                self._running = None
                self._running_since = 0.0

    def running_now(self, brain: str) -> dict:
        """The loop of this brain running right now: {"slug", "since"}, or {} when none is."""
        current = self._running
        if current and current[0] == str(Path(self.deps.brain_root(brain)).resolve()):
            return {'slug': current[1], 'since': self._running_since}
        return {}

    async def _run_cycle_inner(self, brain: str, slug: str, loop: dict, reason: str) -> dict:
        vault_root = self.deps.brain_root(brain)
        title = f'{slug} · loop ({loop["goal"]}/{loop["mode"]}) - {reason}'
        started_on = _today_str()  # the round counts toward the day it started on

        def close(summary: str, verify_line: str, failed: bool) -> dict:
            return self._close_round(
                brain, vault_root, loop, reason, started_on, summary, verify_line, failed
            )

        # Run now pressed by hand is the owner stepping in: clear the pause and the streak.
        if reason == 'manual':
            before = self.read_state(brain).get(slug, {})
            if before.get('auto_paused_reason') or before.get('fail_streak'):
                self._update_state(brain, slug, auto_paused_reason='', fail_streak=0)

        # Where the round works: the vault by default, an absolute path for code loops.
        cwd = vault_root
        workspace = loop['workspace']
        if workspace and workspace != 'vault':
            if not Path(workspace).is_dir():
                return close(f"{_ERROR_PREFIX} workspace '{workspace}' không tồn tại", '', True)
            cwd = str(Path(workspace))

        prompt, skip = await self._build_prompt(loop)
        if skip:
            self._append_log(brain, title, skip)
            # No 'day' here: a skip spends no daily quota, and writing day without resetting
            # runs_today would carry yesterday's count over and block max_runs_per_day all day.
            self._update_state(
                brain, slug, last_run=time.time(), last_summary=skip[:200], last_status='no-data'
            )
            return {'ok': True, 'summary': skip}
        # Read before this round is logged, so the digest holds earlier rounds only.
        prompt += self._previous_rounds_block(brain, slug)

        sysprompt, assistant = await self._round_system_prompt(brain, slug, loop)
        spec = await self._assistant_engine_spec(brain, assistant) if assistant else None
        engine = self._make_cli(loop, cwd, sysprompt, brain=brain, agent_spec=spec)
        if engine is None:
            return close(
                f'{_ERROR_PREFIX} không tạo được file MCP rỗng để cô lập (profile code từ chối chạy)',
                '',
                True,
            )
        if not engine.is_available():
            return {
                'ok': False,
                'error': localefmt.chu('Claude CLI chưa cài', 'Claude CLI is not installed'),
            }
        # Same wall-clock ceiling as every other background job (Kanban, reminders); without it
        # a stuck round would stay stuck until the server stops.
        with contextlib.suppress(Exception):
            engine.max_wall_s = aux_engine.bg_max_wall_s()

        summary = await self._collect_answer(engine, prompt)
        if (
            assistant
            and summary
            and not summary.startswith(_ERROR_PREFIX)
            and self.deps.finish_agent_run
        ):
            try:
                summary = self.deps.finish_agent_run(
                    brain, assistant, str(loop.get('body') or ''), summary
                )
            except Exception as exc:
                print(
                    f'[loops] {slug}: assistant run log failed: {type(exc).__name__}: {exc}',
                    file=sys.stderr,
                )

        verify_line, verify_failed = await self._check_round(loop, cwd, brain, summary)
        failed = verify_failed or not summary or summary.startswith(_ERROR_PREFIX)
        _score = job_scorecard.active()
        if _score:
            if verify_failed:
                # The work did not pass its own check: the model's doing.
                _score.fail(job_scorecard.CAUSE_MODEL, verify_line[:120])
            elif failed:
                _score.fail(job_scorecard.CAUSE_OTHER, (summary or 'không phản hồi')[:120])
            else:
                _score.ok()
        return close(summary or f'{_ERROR_PREFIX} fork không phản hồi', verify_line, failed)

    async def _round_system_prompt(self, brain: str, slug: str, loop: dict) -> Tuple[str, str]:
        """(system prompt, assistant slug or '') for a round."""
        if loop.get('agent') and self.deps.build_agent_prompt:
            # Made in a partner chat: the round runs as that assistant, or as Naota if it is gone.
            try:
                prompt = await asyncio.to_thread(self.deps.build_agent_prompt, brain, loop['agent'])
                return prompt, loop['agent']
            except Exception as exc:
                print(
                    f"[loops] {slug}: assistant '{loop['agent']}' unavailable, running as Naota: "
                    f'{type(exc).__name__}: {exc}',
                    file=sys.stderr,
                )
        # On a worker thread: it reads every skill, agent and plugin of the brain, and on the
        # event loop it froze the whole server for 2 to 5 s on the owner's VPS (GET /health/loop).
        prompt = await asyncio.to_thread(self.deps.build_system_prompt, brain)
        return prompt, ''

    @staticmethod
    async def _collect_answer(engine, prompt: str) -> str:
        # An engine that blows up mid-way (network gone, CLI died) must become a logged error
        # round that counts toward fail_streak. Letting the exception escape once left the
        # state untouched, so _most_overdue picked the same loop on every tick, forever, silently.
        answer = ''
        try:
            async for event in engine.query(prompt):
                kind = event['type']
                if kind == 'final':
                    answer = event.get('content', '') or answer
                elif kind == 'error':
                    answer = f'{_ERROR_PREFIX} ' + event['content'][:200]
        except Exception as exc:
            answer = f'{_ERROR_PREFIX} {type(exc).__name__}: {exc}'[:200]
        return answer

    async def _check_round(
        self, loop: dict, cwd: str, brain: str, summary: str
    ) -> Tuple[str, bool]:
        """Independent read-only check against the six criteria (verify_rubric.py) and this
        loop's focus. Returns (verify line, failed); ('', False) when there is nothing to check."""
        worth_checking = (
            loop['mode'] in _WRITING_MODES
            and summary
            and not summary.startswith(_ERROR_PREFIX)
            and 'không có việc mới' not in summary.lower()
        )
        if not worth_checking:
            return '', False
        checker = self._make_cli(
            loop, cwd, verify_rubric.LOOP_VERIFIER_ROLE, for_verify=True, brain=brain
        )
        if checker is None:
            return '', False
        focus = verify_rubric.loop_focus(loop['tools_profile'], loop['goal'], loop['mode'])
        verdict_text = ''
        async for event in checker.query(verify_rubric.loop_verifier(summary, focus)):
            if event['type'] == 'final':
                verdict_text = event.get('content', '') or verdict_text
        blob = re.search(r'\{.*\}', verdict_text, re.DOTALL)
        if blob is None:
            return '', False
        try:
            verdict = json.loads(blob.group(0))
        except json.JSONDecodeError:
            return 'Kiểm chứng: không parse được', False
        passed = bool(verdict.get('pass'))
        label = '✓ Đạt' if passed else '✗ Chưa đạt'
        return f'{label}: {verdict.get("reason", "")}', not passed

    def _close_round(
        self,
        brain: str,
        vault_root: str,
        loop: dict,
        reason: str,
        day: str,
        summary: str,
        verify_line: str,
        failed: bool,
    ) -> dict:
        """Record a finished round: state, legacy mirror, log, report, pause alerts."""
        slug = loop['slug']
        before = self.read_state(brain).get(slug, {})
        streak = int(before.get('fail_streak', 0)) + 1 if failed else 0
        patch = {
            'last_run': time.time(),
            'last_summary': summary[:1000],
            'last_status': verify_line or ('lỗi' if failed else 'ok'),
            'runs_today': (int(before.get('runs_today', 0)) if before.get('day') == day else 0) + 1,
            'day': day,
            'fail_streak': streak,
        }
        paused_now = streak >= 3 and not before.get('auto_paused_reason')
        if paused_now:
            patch['auto_paused_reason'] = (
                f'Tự tạm dừng {_local_now():%d/%m %H:%M}: 3 lần lỗi/kiểm chứng không đạt liên tiếp'
            )
        self._update_state(brain, slug, **patch)
        if slug == LEGACY_SLUG:
            self._mirror_legacy_state(patch)

        log_body = summary
        if verify_line:
            log_body += f'\n\n**Kiểm chứng:** {verify_line}'
        if paused_now:
            log_body += (
                f'\n\n⚠ **{patch["auto_paused_reason"]}** - bật lại hoặc bấm Chạy ngay để tiếp tục.'
            )
        self._append_log(
            brain, f'{slug} · loop ({loop["goal"]}/{loop["mode"]}) - {reason}', log_body
        )

        # Report every round to whoever asked for the loop (Naota's default; notify: false in
        # the frontmatter silences a noisy one). An empty owner_chat lands in the Naota Core
        # of the loop's brain (it used to be the first Telegram ID).
        reported = False
        if loop.get('notify', True) and self.deps.report:
            reported = self._send_round_report(
                vault_root, loop, reason, summary, verify_line, failed, paused_now, patch
            )
        if paused_now:
            self._raise_pause_alarms(vault_root, loop, summary, reported)
        return {
            'ok': not failed,
            'summary': summary,
            'verify': verify_line,
            'auto_paused': paused_now or bool(before.get('auto_paused_reason')),
        }

    def _send_round_report(
        self,
        vault_root: str,
        loop: dict,
        reason: str,
        summary: str,
        verify_line: str,
        failed: bool,
        paused_now: bool,
        patch: dict,
    ) -> bool:
        slug = loop['slug']
        mark = '⚠' if failed else '✅'
        lines = [
            localefmt.chu(
                f"{mark} Loop '{loop['name']}' vừa chạy ({reason}).",
                f"{mark} Loop '{loop['name']}' just ran ({reason}).",
            )
        ]
        if summary:
            lines.append(summary[:1500])
        if verify_line:
            lines.append(localefmt.chu('Kiểm chứng: ', 'Verification: ') + verify_line)
        if paused_now:
            resume_hint = localefmt.chu(
                ' - bật lại hoặc bấm Chạy ngay để tiếp tục.',
                ' - turn it back on or press Run now to continue.',
            )
            lines.append('⚠ ' + patch['auto_paused_reason'] + resume_hint)
        # Card for the web chat box (dashboard/chat-viec.js). Its header already shows the
        # status and the loop name, so the web copy leaves out the emoji opening line.
        card = {
            'kind': 'loop',
            'id': slug,
            'title': str(loop.get('name') or slug)[:160],
            'status': 'blocked' if paused_now else 'failed' if failed else 'done',
        }
        full_text = '\n\n'.join(lines)
        web_text = '\n\n'.join(lines[1:]) or lines[0]
        try:
            extras = {}
            # The loop's own brain (an empty owner_chat lands in its Naota Core) and one key per
            # run, so a retried report is filed once.
            if _takes_keyword(self.deps.report, 'brain'):
                extras['brain'] = vault_root
                extras['dedup'] = f'loop:{vault_root}:{slug}:{patch["last_run"]}'
            # A NAOTA_ASK / NAOTA_CARD block becomes tap buttons on the owner's Telegram.
            buttons = channel_context.reply_buttons(full_text)
            if buttons and _takes_keyword(self.deps.report, 'buttons'):
                extras['buttons'] = buttons
            # Telegram is plain text, so NAOTA_METRICS/NAOTA_ASK blocks are stripped first or
            # the raw "<!-- NAOTA_...: ... -->" would show (the loop prompt shares CLAUDE.md).
            #
            # A clean round goes out quiet: it still reaches every channel and the inbox, just
            # without the red dot and the phone push. A loop pinging the phone every 15
            # minutes gets notifications turned off altogether, and then the rounds worth
            # hearing about (broken, paused) are lost too. Same rule as Kanban jobs: only what
            # needs the owner's hand may make noise.
            asyncio.create_task(
                self.deps.report(
                    loop.get('owner_chat', ''),
                    channel_context.strip_control_blocks(full_text),
                    quiet=not (failed or paused_now),
                    viec=card,
                    web=channel_context.strip_control_blocks(web_text),
                    **extras,
                )
            )
        except Exception:
            return False
        return True

    def _raise_pause_alarms(
        self, vault_root: str, loop: dict, summary: str, reported: bool
    ) -> None:
        """A loop just paused itself: file an incident, and broadcast to every admin (a rare
        safety event) unless the per-round report already told its owner."""
        slug = loop['slug']
        if self.deps.incident_hook:
            with contextlib.suppress(Exception):
                self.deps.incident_hook(
                    'loop',
                    f'{vault_root}::{slug}',
                    brain=vault_root,
                    title=str(loop.get('name') or slug),
                    error=summary[:1500],
                    request=str(loop.get('body') or '')[:1500],
                    chat=str(loop.get('owner_chat') or ''),
                )
        if reported or not self.deps.notify:
            return
        name = loop['name']
        with contextlib.suppress(Exception):
            asyncio.create_task(
                self.deps.notify(
                    localefmt.chu(
                        f"⚠ Loop '{name}' ({slug}) đã tự tạm dừng sau 3 lần lỗi liên tiếp. "
                        'Mở trang Việc định kỳ để xem log.',
                        f"⚠ Loop '{name}' ({slug}) paused itself after 3 failures in a row. "
                        'Open the Recurring work page to see the log.',
                    )
                )
            )

    # ---------------- views for the API and automations ----------------

    def loop_view(self, brain: str, lp: dict, st_all: Optional[dict] = None) -> dict:
        """Definition plus state, next_run and running: for GET /loops and the Schedule tab."""
        state = st_all if st_all is not None else self.read_state(brain)
        entry = state.get(lp['slug'], {})
        last_run = float(entry.get('last_run', 0))
        paused = entry.get('auto_paused_reason', '')
        scheduled = lp['enabled'] and not entry.get('auto_paused_reason')
        view = dict(lp)
        view.update(
            last_run=last_run,
            last_summary=entry.get('last_summary', ''),
            last_status=entry.get('last_status', ''),
            runs_today=self._runs_today(entry),
            fail_streak=int(entry.get('fail_streak', 0)),
            auto_paused_reason=paused,
            next_run=last_run + lp['interval_min'] * 60 if scheduled else 0,
            running=self._is_running(brain, lp['slug']),
        )
        return view

    def toggle(self, brain: str, slug: str) -> Optional[dict]:
        loop = self.get_loop(brain, slug)
        if loop is None:
            return None
        loop['enabled'] = not loop['enabled']
        if loop['enabled']:  # switched on by the owner: clear any auto-pause
            self._update_state(brain, slug, auto_paused_reason='', fail_streak=0)
        self.save_loop(brain, loop)
        self.register_brain(brain)
        return loop

    def _is_running(self, brain: str, slug: str) -> bool:
        current = self._running
        if not current or current[1] != slug:
            return False
        return current[0] == str(Path(self.deps.brain_root(brain)).resolve())

    def _running_slug(self) -> str:
        return self._running[1] if self._running else ''

    def _busy_reply(self) -> dict:
        return {
            'ok': False,
            'error': localefmt.chu('Đang chạy một vòng khác', 'Another cycle is running'),
        }

    # ---------------- HTTP routes ----------------

    def _build_router(self) -> APIRouter:
        router = APIRouter()

        # ---- /loops/* ----

        @router.get('/loops')
        def loops_list(brain: str = Query('brain')):
            self.ensure_migrated()
            state = self.read_state(brain)
            views = [self.loop_view(brain, item, state) for item in self.list_loops(brain)]
            if views:
                # The brain has loops (a chat may have written the file directly): let the
                # scheduler know about it.
                self.register_brain(brain)
            return {
                'loops': views,
                'running': self.lock.locked(),
                'running_slug': self._running_slug(),
            }

        @router.post('/loops')
        async def loops_save(
            name: str = Form(...),
            slug: str = Form(''),
            enabled: str = Form(None),
            goal: str = Form(None),
            mode: str = Form('full'),
            interval_min: str = Form('60'),
            workspace: str = Form(None),
            tools_profile: str = Form(None),
            quiet_hours: str = Form(None),
            max_runs_per_day: str = Form(None),
            owner_chat: str = Form(None),
            notify: str = Form(None),
            body: str = Form(''),
            brain: str = Form('brain'),
        ):
            self.ensure_migrated()
            return self._save_from_form(
                brain,
                name=name,
                slug=slug,
                enabled=enabled,
                goal=goal,
                mode=mode,
                interval_min=interval_min,
                workspace=workspace,
                tools_profile=tools_profile,
                quiet_hours=quiet_hours,
                max_runs_per_day=max_runs_per_day,
                owner_chat=owner_chat,
                notify=notify,
                body=body,
            )

        @router.post('/loops/toggle')
        async def loops_toggle(slug: str = Form(...), brain: str = Form('brain')):
            self.ensure_migrated()
            loop = self.toggle(brain, slug)
            if not loop:
                return {'ok': False, 'error': 'not found'}
            on = loop['enabled']
            return {'ok': True, 'enabled': on, 'status': 'active' if on else 'paused'}

        @router.post('/loops/delete')
        async def loops_delete(slug: str = Form(...), brain: str = Form('brain')):
            if self.delete_loop(brain, slug):
                return {'ok': True}
            return {'ok': False, 'error': 'not found'}

        @router.post('/loops/move')
        async def loops_move(
            slug: str = Form(...), from_brain: str = Form(...), to_brain: str = Form(...)
        ):
            self.ensure_migrated()
            return self.move_loop(from_brain, to_brain, slug)

        @router.post('/loops/run-now')
        async def loops_run_now(slug: str = Form(...), brain: str = Form('brain')):
            if self.lock.locked():
                return self._busy_reply()
            if not self.get_loop(brain, slug):
                return {'ok': False, 'error': 'not found'}
            self.register_brain(brain)
            asyncio.create_task(self.run_cycle(brain, slug, 'manual'))
            return {'ok': True, 'started': True}

        @router.get('/loops/log')
        async def loops_log(
            brain: str = Query('brain'), slug: str = Query(''), limit: int = Query(10)
        ):
            # Reading the log files happens on a worker thread, not on the event loop.
            entries = await asyncio.to_thread(self._log_entries, brain, slug, limit)
            return {
                'entries': entries,
                'running': self.lock.locked(),
                'running_slug': self._running_slug(),
            }

        @router.post('/loops/stop')
        async def loops_stop():
            return {'ok': True, 'cancelled': cancel_all('loop')}

        # ---- legacy /loop/* shims, all pointing at the vong-lap-goc loop ----

        @router.get('/loop/config')
        async def loop_config_get():
            self.ensure_migrated()
            cfg = self.read_config()
            next_run = 0
            if cfg.get('enabled'):
                next_run = cfg['last_run'] + max(5, int(cfg.get('interval_min', 60))) * 60
            cfg['next_run'] = next_run
            cfg['running'] = self.lock.locked()
            return cfg

        @router.post('/loop/config')
        async def loop_config_set(
            enabled: str = Form(None),
            mode: str = Form(None),
            goal: str = Form(None),
            interval_min: str = Form(None),
            brain: str = Form(None),
            custom_goal: str = Form(None),
        ):
            cfg = self.read_config()
            if custom_goal is not None:
                cfg['custom_goal'] = custom_goal
            if enabled is not None:
                cfg['enabled'] = enabled in _TRUTHY_FORM
            if mode in _MODES:
                cfg['mode'] = mode
            if goal in GOALS:
                cfg['goal'] = goal
            if interval_min is not None:
                try:
                    cfg['interval_min'] = max(5, int(interval_min))
                except ValueError:
                    pass
            if brain:
                cfg['brain'] = brain
            self.write_config(cfg)
            return {'ok': True, 'config': cfg}

        @router.post('/loop/run-now')
        async def loop_run_now():
            if self.lock.locked():
                return {'ok': False, 'error': localefmt.chu('Đang chạy', 'Already running')}
            self.ensure_migrated()
            brain = self._load_legacy_file().get('brain') or 'brain'
            if not self.get_loop(brain, LEGACY_SLUG):
                return {
                    'ok': False,
                    'error': localefmt.chu(
                        f'Chưa có loop {LEGACY_SLUG}', f'Loop {LEGACY_SLUG} does not exist yet'
                    ),
                }
            asyncio.create_task(self.run_cycle(brain, LEGACY_SLUG, 'manual'))
            return {'ok': True, 'started': True}

        @router.post('/loop/stop')
        async def loop_stop():
            return {'ok': True, 'cancelled': cancel_all('loop')}

        @router.get('/loop/log')
        async def loop_log(brain: str = Query('brain'), limit: int = Query(10)):
            return {'entries': self._log_entries(brain, '', limit), 'running': self.lock.locked()}

        return router

    def _save_from_form(self, brain: str, **form) -> dict:
        """POST /loops: create a loop or edit one. The simple form (name and description) leaves
        goal, workspace, tools_profile, quiet hours and the daily cap out; an edit keeps the
        loop's own values and a new loop gets safe defaults (goal=custom, free-form)."""
        mode = form['mode']
        if mode not in _MODES:
            return {
                'ok': False,
                'error': localefmt.chu(
                    'mode phải là suggest, auto hoặc full', 'mode must be suggest, auto or full'
                ),
            }
        # Look the old loop up by the slug as typed first (a free stem, Vietnamese for example),
        # then by its ASCII form, so Edit overwrites the original instead of forking a copy.
        typed = (form['slug'] or form['name']).strip()
        old = self.get_loop(brain, typed) or self.get_loop(brain, _slugify(typed))

        def keep(value, key, default):
            if value is not None:
                return value
            return old[key] if old else default

        goal = form['goal'] or (old['goal'] if old else 'custom')
        if goal not in GOALS:
            options = '/'.join(GOALS)
            return {
                'ok': False,
                'error': localefmt.chu(
                    f'goal phải là 1 trong {options}', f'goal must be one of {options}'
                ),
            }
        profile = form['tools_profile'] or (old['tools_profile'] if old else 'vault-safe')
        if profile not in ('vault-safe', 'code'):
            return {
                'ok': False,
                'error': localefmt.chu(
                    'tools_profile phải là vault-safe hoặc code',
                    'tools_profile must be vault-safe or code',
                ),
            }
        workspace = (keep(form['workspace'], 'workspace', 'vault') or 'vault').strip() or 'vault'
        if workspace != 'vault' and not Path(workspace).is_dir():
            return {
                'ok': False,
                'error': localefmt.chu(
                    f"workspace '{workspace}' không tồn tại",
                    f"workspace '{workspace}' does not exist",
                ),
            }
        quiet = keep(form['quiet_hours'], 'quiet_hours', '')
        cap_raw = form['max_runs_per_day']
        if cap_raw is None:
            cap_raw = str(old['max_runs_per_day']) if old else '0'
        try:
            interval = max(5, int(form['interval_min'] or 60))
        except ValueError:
            interval = 60
        try:
            cap = max(0, int(cap_raw or 0))
        except ValueError:
            cap = 0
        if form['enabled'] is not None:
            enabled = form['enabled'] in _TRUTHY_FORM
        else:
            enabled = bool(old and old['enabled'])
        # The web form sends no owner_chat: keep the old loop's, or '' (reports go to Naota Core).
        owner = keep(form['owner_chat'], 'owner_chat', '')
        if form['notify'] is not None:
            notify = form['notify'] in (*_TRUTHY_FORM, 'yes')
        else:
            notify = bool(old['notify']) if old else True
        slug = old['slug'] if old else _slugify(typed)
        saved = self.save_loop(
            brain,
            {
                'slug': slug,
                'name': form['name'].strip() or slug,
                'enabled': enabled,
                'goal': goal,
                'mode': mode,
                'interval_min': interval,
                'workspace': workspace,
                'tools_profile': profile,
                'quiet_hours': quiet.strip(),
                'max_runs_per_day': cap,
                'owner_chat': (owner or '').strip(),
                'notify': notify,
                'body': form['body'],
                'bot_id': old['bot_id'] if old else '',
                'agent': old['agent'] if old else '',
            },
        )
        self.register_brain(brain)
        return {'ok': True, 'loop': self.loop_view(brain, saved)}


# ---------------- per-goal prompts ----------------


def _business_prompt(loop: dict, scope: str, writes: bool) -> str:
    # This round used to be seeded with numbers from the dashboard card job (/metrics). That
    # job was removed: it spawned an agent with MCP every time the dashboard opened, burning
    # quota on a table nobody read. The loop now fetches its own numbers through MCP.
    opening = (
        'VÒNG TỰ CẢI THIỆN - MỤC TIÊU: CẢI THIỆN CHỈ SỐ KINH DOANH.\n'
        'BƯỚC 1 - lấy số thật: xem các MCP đang kết nối rồi lấy 3-6 chỉ số kinh doanh quan '
        'trọng nhất của kỳ hiện tại, có so kỳ trước nếu lấy được. Ưu tiên nguồn theo thứ tự: '
        'Pancake POS (tool pos_*) → kênh bán / mạng xã hội → quảng cáo → bất kỳ nguồn kinh '
        'doanh nào khác. Dùng số THẬT, KHÔNG bịa. Nếu KHÔNG có nguồn kinh doanh nào đang đấu '
        'thì dừng vòng và báo đúng một câu là chưa có nguồn dữ liệu.\n'
        'BƯỚC 2 - phân tích: Đọc thêm context trong vault (Wiki marketing/sales/funnel/content, '
        'data cache, projects) để hiểu bối cảnh. Xác định CHỈ SỐ YẾU NHẤT hoặc đòn bẩy lớn '
        'nhất, rồi đề ra 1 hành động khả thi TUẦN NÀY để cải thiện nó (vd: ý tưởng + caption '
        'content nháp, khung email, kịch bản khuyến mãi, điểm tối ưu funnel, danh sách lead cần '
        'gọi lại).\n'
        'Báo cáo phải NÊU RÕ các con số đã lấy được ở bước 1, kèm nguồn.\n'
    )
    if writes:
        closing = (
            "GHI kết quả vào vault: tạo/cập nhật 1 note kế hoạch trong '05 - Projects' (đặt tên "
            "rõ, vd 'Cải thiện [chỉ số] - <ngày>'), kèm vật liệu nháp. Nếu cần hành động → thêm "
            'task vào Daily Log hôm nay.\n'
            'Báo cáo NGẮN: nhắm chỉ số nào, hành động gì, đã ghi file nào.'
        )
    else:
        closing = (
            'CHẾ ĐỘ ĐỀ XUẤT - chỉ phân tích, KHÔNG ghi file. Nêu chỉ số yếu nhất + 2-3 đề xuất '
            'hành động cụ thể để cải thiện.'
        )
    return opening + scope + closing


def _product_prompt(loop: dict, scope: str, writes: bool) -> str:
    opening = (
        'MỤC TIÊU: TỰ CẢI THIỆN NAOTA hữu dụng hơn với người dùng.\n'
        'Đọc log hội thoại gần đây (Memory/conversations) + các agent/workflow trong Naota/ + '
        'ghi chú phản hồi. Nhận diện: người dùng hay vướng gì, yêu cầu lặp lại gì, thiếu '
        'agent/workflow/skill nào, chỗ nào gây khó. KHÔNG sửa code server.\n'
    )
    if writes:
        closing = (
            'Thực hiện 1 cải tiến cụ thể: tạo/cải thiện 1 agent hoặc workflow trong Naota/ (đúng '
            "format frontmatter), hoặc ghi 1 note đề xuất cải tiến UX/tính năng vào '05 - "
            "Projects'. Báo cáo NGẮN: cải tiến gì, file nào, vì sao."
        )
    else:
        closing = (
            'CHẾ ĐỘ ĐỀ XUẤT - chỉ đọc, không ghi. Liệt kê 3-5 cải tiến giá trị nhất để Naota hữu '
            'dụng hơn (mỗi cái 1 dòng + lý do).'
        )
    return opening + scope + closing


def _custom_prompt(loop: dict, scope: str, writes: bool) -> str:
    task = (loop.get('body') or '').strip() or 'Cải thiện vault theo cách hữu ích nhất bạn thấy.'
    if writes:
        closing = (
            'Làm TRỌN 1 lượt nhiệm vụ trên: đủ MỌI bước nhiệm vụ ghi, theo đúng thứ tự, không '
            'dừng sau bước đầu. Bước nào lỗi thì ghi chú lỗi rồi làm tiếp bước sau. Báo cáo '
            'ngắn: đã làm những bước nào, bước nào lỗi, chạm file nào.'
        )
    else:
        closing = (
            'CHẾ ĐỘ ĐỀ XUẤT - chỉ đọc, không ghi file. Đề xuất 2-3 hành động cụ thể cho nhiệm '
            'vụ trên.'
        )
    return f'NHIỆM VỤ CỦA LOOP NÀY (mỗi vòng làm TRỌN 1 lượt rồi dừng):\n{task}\n{scope}' + closing


def _brain_prompt(loop: dict, scope: str, writes: bool) -> str:
    # goal == 'brain': thicken the second brain.
    if not writes:
        return (
            'VÒNG TỰ CẢI THIỆN (làm dày bộ não, chế độ ĐỀ XUẤT - chỉ đọc).\n'
            'Quét vault, liệt kê 3-5 việc giá trị nhất: source unprocessed, _open-questions mở, '
            "lỗi Wiki, task quá hạn. Mỗi việc 1 dòng '- [loại] mô tả → hành động'. Không có gì "
            "→ 'Không có việc mới'."
        )
    return (
        'VÒNG TỰ CẢI THIỆN (làm dày bộ não, chế độ TỰ LÀM).\n'
        'Chọn ĐÚNG 1 việc giá trị nhất: (1) INGEST 1 source unprocessed, (2) trả lời 1 '
        '_open-question, (3) sửa 1 lỗi Wiki (broken link/thiếu citation/orphan/trùng). TUÂN THỦ '
        'quy ước CLAUDE.md + cập nhật index.md & log.md.\n'
        + scope
        + "Báo cáo NGẮN: làm gì, chạm file nào. Nếu không có việc → 'Không có việc mới'."
    )


def register(app, deps: LoopDeps) -> LoopFeature:
    """Build the LoopFeature, mount its /loops/* and /loop/* routes, hand it back to main."""
    feature = LoopFeature(deps)
    app.include_router(feature.router)
    return feature
