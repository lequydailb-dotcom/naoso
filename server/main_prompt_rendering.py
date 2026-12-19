"""Text of the ordinary blocks of the main prompt, rendered from values the caller already holds.

The caller does the reading, the authorization, the completeness checks, the ordering and the volatile snapshots.
The legacy defaults keep the production caps. Full-protected mode keeps the raw text of the profile, the memory and
the project instructions; it does not claim to render the complete production surface. Nothing here calls back,
discovers at runtime, reads settings or files, or guards the context.
"""

from __future__ import annotations

import re
from pathlib import Path

# One memory line of MEMORY.md: "- [title](file) - description" (the separator may be a hyphen, en dash or em dash).
_MEM_ITEM_RE = re.compile(r'^(\s*-\s*\[[^\]]*\]\([^)]*\))\s*[-\u2013\u2014]?\s*(.*)$')
_LINK_TARGET = re.compile(r'\]\(([^)]*)\)')
_ELLIPSIS = '\u2026'

# Description lengths tried in turn before any memory line is dropped; None keeps only title and link.
_DESCRIPTION_STEPS = (100, 60, None)
# Room kept for the closing note when lines have to be dropped.
_NOTE_ROOM = 300
_HIDDEN_NAMES_MAX = 1200

# Mirrors skill_router.SKILL_LIST_CHAR_BUDGET; this module imports nothing of Naota.
SKILL_LIST_CHAR_BUDGET = 4000


def _kept(text: str, raw: bool, cap: int | None = None) -> str:
    """The text as protected mode keeps it, or stripped (and cut at `cap`) as the legacy mode does."""
    if raw:
        return text
    stripped = text.strip()
    return stripped if cap is None else stripped[:cap]


def render_profile_block(
    text: str, *, profile_max: int = 4000, preserve_full_protected: bool = False
) -> str:
    """The owner's profile. It comes before the brain's memory, which wins where they disagree."""
    content = _kept(text, preserve_full_protected, profile_max)
    if not content:
        return ''
    heading = '\n\n# === HỒ SƠ NGƯỜI DÙNG (user profile: every brain, written by the user) ===\n'
    guidance = (
        "How the user wants to be addressed, and the language, layout and level of detail they want. The brain's own "
        'memory below wins where the two differ.\n'
    )
    return heading + guidance + content


def render_project_instructions(
    name: str, text: str, *, instructions_max: int, preserve_full_protected: bool = False
) -> str:
    """A project's protected instructions only, never its source documents or fixture contents."""
    if not _kept(text, preserve_full_protected):
        return ''
    content = _kept(text, preserve_full_protected, instructions_max)
    return f'\n\n# === HƯỚNG DẪN RIÊNG CỦA PROJECT: {name} ===\n{content}'


def _shorten_descriptions(lines: list[str], limit: int | None) -> str:
    """The index with every memory description cut to `limit` characters (None drops descriptions)."""
    out = []
    for line in lines:
        item = _MEM_ITEM_RE.match(line)
        if item is None:
            out.append(line)
            continue
        head = item.group(1)
        description = item.group(2).strip()
        if not description or limit is None:
            out.append(head)
        elif len(description) <= limit:
            out.append(f'{head} - {description}')
        else:
            out.append(f'{head} - {description[:limit].rstrip()}{_ELLIPSIS}')
    return '\n'.join(out)


def _memory_slug(line: str) -> str:
    """The file stem a memory line links to, '' for anything else."""
    item = _MEM_ITEM_RE.match(line)
    target = _LINK_TARGET.search(item.group(1)) if item else None
    return Path(target.group(1).strip()).stem if target else ''


def fit_memory_index(mem: str, cap: int) -> str:
    """Bring the memory index under `cap` without losing a single memory until there is no other way.

    The steps, gentlest first: as it is, descriptions cut to 100 characters, to 60, title and link only, and only
    then dropping lines, with a note on where to read on. Shorter descriptions cost no recall: the title and the
    file path stay, and the full detail is still in memory/facts/*.md, readable at any time. Losing a whole line
    is losing a memory, so that is the LAST step.
    """
    if len(mem) <= cap:
        return mem
    lines = mem.split('\n')
    for limit in _DESCRIPTION_STEPS:
        shortened = _shorten_descriptions(lines, limit)
        if len(shortened) <= cap:
            return shortened + (
                '\n\n> (Descriptions in this index were shortened to fit the context. The full detail of '
                'each memory is in its own file under memory/facts/ - read it when needed.)'
            )

    # Last step: lines must go. The FIRST lines stay (the founding memories, written earliest), and the note says
    # how many are left out and how to read on, so nothing disappears silently. The hidden memories are also NAMED
    # (file names only, within a small budget): a model cannot look up a memory it does not know exists, and with
    # only a count "who is Lan?" got "I do not know" while facts/lan-em-gai.md sat unread on disk.
    names_budget = min(_HIDDEN_NAMES_MAX, cap // 5)
    room = cap - _NOTE_ROOM - names_budget
    bare = _shorten_descriptions(lines, None).split('\n')
    kept: list[str] = []
    size = 0
    for line in bare:
        if size + len(line) + 1 > room:
            break
        kept.append(line)
        size += len(line) + 1
    listed = sum(1 for line in kept if _MEM_ITEM_RE.match(line))
    left_out = sum(1 for line in lines if _MEM_ITEM_RE.match(line)) - listed

    names: list[str] = []
    spent = 0
    for line in bare[len(kept) :]:
        slug = _memory_slug(line)
        if not slug:
            continue
        if spent + len(slug) + 2 > names_budget:
            names.append(_ELLIPSIS)
            break
        names.append(slug)
        spent += len(slug) + 2
    named = ''
    if names:
        named = (
            f' Their file names: {", ".join(names)}. For any of them, read memory/facts/<name>.md.'
        )
    return '\n'.join(kept) + (
        f'\n\n> (The index is too long, so {left_out} memories are not listed here.{named} '
        'Read memory/MEMORY.md for the full list, and memory/facts/ for the details.)'
    )


def render_memory_block(
    text: str, *, memory_cap: int, preserve_full_protected: bool = False
) -> str:
    """The long-term memory block: the legacy fitting unless the host asks for the full protected text."""
    if not _kept(text, preserve_full_protected):
        return ''
    body = text if preserve_full_protected else fit_memory_index(text, memory_cap)
    return '\n\n# === BỘ NHỚ DÀI HẠN (long-term memory, preloaded) ===\n' + body


def render_agentic_paths(root, agents, workflows, loops, skills) -> str:
    """Where the agentic files go, from paths already captured: no folder is resolved or created here."""
    rows = (
        f'- AGENT: create/edit at `{agents}/<slug>.md`\n',
        f'- WORKFLOW: create/edit at `{workflows}/<slug>.md`\n',
        f'- LOOP (an endlessly repeating task): create/edit at `{loops}/<slug>.md`\n',
        f'- SKILL: create/edit at `{skills}/<slug>/SKILL.md` (mirrored to .claude/skills by itself for native Claude)\n',
    )
    other_files = (
        f'- OTHER FILES (articles, reports, drafts, data): write them INSIDE the vault root above with an '
        f'ABSOLUTE path `{root}/<folder>/<file name>`. NEVER write relative to the working directory '
        'and never outside the vault: a file outside the vault does not show on the Files page and is '
        'lost on update. In your answer, link with a path RELATIVE to the vault root '
        '(e.g. `posts/post-1.txt`), do NOT use the `file://` scheme and do not encode %20 even if the '
        'harness says otherwise (the chat and Telegram cannot open those), and link ONLY to files '
        'actually written. When counting or listing '
        'files (e.g. "how many posts are left"), list the folder again with a tool right then; '
        'do not recall it from an earlier turn.\n'
    )
    from_chat = (
        'When the user asks to create/edit an agent, workflow or loop from chat, write the .md file in '
        "the right format (see 'Creating/editing Agents and Workflows from chat' and 'Orchestration' in "
        'the system prompt) at the ABSOLUTE PATH above. The Agents, Workflows and Recurring pages pick up '
        'the new file by themselves.'
    )
    heading = f'\n\n# === LỚP AGENTIC (agentic layer: the working vault) ===\nVault root: {root}\n'
    return heading + ''.join(rows) + other_files + from_chat


def _skills_line(skills: list) -> str:
    enabled = [skill for skill in skills if skill['enabled']]
    groups = sorted({skill['group'] for skill in enabled})
    return f'Skills: {len(enabled)} skills (groups: {", ".join(groups[:12])})'


def _plugins_line(plugins: list) -> str:
    live = [plugin for plugin in plugins if plugin.get('loaded')]
    if not live:
        return ''
    tools = [tool for plugin in live for tool in plugin.get('tools', [])]
    line = 'Plugins running: ' + ', '.join(plugin['name'] for plugin in live[:12])
    if tools:
        line += f' (tool: {", ".join(tools[:12])})'
    return line


def render_capability_summary(c: dict, latest_workflow_line: str = '') -> str:
    """The capabilities already observed by the caller; no plugin is discovered or loaded here."""
    if not any(c.values()):
        return ''
    parts = [
        '\n\n# === NĂNG LỰC NAOTA HIỆN CÓ (current capabilities: details and triggers in `Naota/index.md`) ==='
    ]
    if c['agents']:
        parts.append('Agents: ' + ', '.join(agent['name'] for agent in c['agents'][:30]))
    if c['skills']:
        parts.append(_skills_line(c['skills']))
    if c['workflows']:
        active = [flow['name'] for flow in c['workflows'][:20] if flow['status'] == 'active']
        parts.append('Workflows: ' + ', '.join(active))
    if latest_workflow_line:
        parts.append(latest_workflow_line)
    if c['loops']:
        states = [
            f'{loop["name"]}({"on" if loop["enabled"] else "off"})' for loop in c['loops'][:20]
        ]
        parts.append('Loops: ' + ', '.join(states))
    plugins = _plugins_line(c.get('plugins', []))
    if plugins:
        parts.append(plugins)
    parts.append('Before creating a new capability, check this index so you do not duplicate one.')
    return '\n'.join(parts)


def _folded(meta: dict, key: str) -> str:
    return str(meta.get(key) or '').casefold()


def skill_router_order(metas: list) -> list:
    """Every skill in the router's fixed order: by group, then by slug, ignoring case. Fixed rather than by use, so
    the system prompt is the same from turn to turn and the provider's prompt cache keeps holding it."""
    return sorted(metas, key=lambda meta: (_folded(meta, 'group'), _folded(meta, 'slug')))


def render_skill_router(
    visible_metas: list,
    *,
    skills_dir,
    hidden_count: int = 0,
    description_max: int = 150,
    char_budget: int = SKILL_LIST_CHAR_BUDGET,
) -> str:
    """The skill router: EVERY enabled skill named by slug, grouped, and how to use them.

    This list once carried descriptions cut at 150 characters, at most 40 entries and 4,000 characters, so a brain
    with 44 skills showed 21 and hid the rest. Descriptions now reach the model through the turn's suggestions
    (skill_finder: the few that fit, in full) and through the skill search, so the list only has to say what exists,
    about 25 characters a skill. `description_max` stays for callers of the old signature and is not used. Past
    `char_budget` (about 150 skills) the rest is counted, and the search finds them."""
    if not visible_metas and hidden_count <= 0:
        return ''
    groups: dict[str, list[str]] = {}
    for meta in skill_router_order(visible_metas):
        group = str(meta.get('group') or '').strip() or 'General'
        groups.setdefault(group, []).append(str(meta.get('slug') or ''))
    hidden = max(0, hidden_count)
    lines = [
        '\n\n# === SKILL KHẢ DỤNG (skill router: works on EVERY engine) ===',
        f"{len(visible_metas) + hidden} skills, named by group (slug only; descriptions come with the turn's "
        'suggestions):',
    ]
    spent = 0
    unnamed = hidden
    for group, slugs in groups.items():
        named = []
        for slug in slugs:
            cost = len(slug) + 2
            if spent + cost > char_budget:
                unnamed += 1
                continue
            named.append(slug)
            spent += cost
        if named:
            lines.append(f'- {group}: ' + ', '.join(named))
    if unnamed > 0:
        lines.append(
            f'{_ELLIPSIS}(+{unnamed} more skills not named here; `naota_use_skill(find=...)` finds them)'
        )
    lines.append(
        'HOW TO USE: a turn may open with "[Skills that may fit this request...": the skills Naota ranked best for '
        'it, with their whole description. When the request MATCHES a skill (there, or by its name here), LOAD it '
        'and FOLLOW it - call tool `naota_use_skill(name=<slug>)` if the engine has it; otherwise open '
        f'`{skills_dir}/<slug>/SKILL.md` with a file-reading tool and follow its instructions. To find a skill for a '
        'job no suggestion covers, `naota_use_skill(find=<what you need>)` searches every skill by its whole '
        'description. Load one only on a real match, never indiscriminately.'
    )
    return '\n'.join(lines)


def render_clock_language(clock_text: str, language_block: str) -> str:
    """The frozen clock, followed by the language contract the caller already resolved."""
    return f'\n\n# === BÂY GIỜ ===\n{clock_text}{language_block}'


def render_usage_block(today_total: dict) -> str:
    """Today's measured usage; with no usage at all the block stays empty, as before."""
    tokens_in = today_total.get('in')
    tokens_out = today_total.get('out')
    if not (tokens_in or tokens_out):
        return ''
    cost = today_total.get('cost')
    cost_text = f', ~${today_total.get("cost", 0):.4f}' if cost else ''
    return (
        "\n\n# === MỨC DÙNG HÔM NAY (today's usage, measured by Naota) ===\n"
        f'{today_total.get("in", 0):,} tokens in + {today_total.get("out", 0):,} tokens out over '
        f'{today_total.get("turns", 0)} turns{cost_text}. Naota MEASURES these tokens ITSELF; they are NOT the '
        "subscription plan's quota (most providers do not expose account quotas through the "
        "API). Per-provider detail is in the 'Usage' panel of the dashboard."
    )
