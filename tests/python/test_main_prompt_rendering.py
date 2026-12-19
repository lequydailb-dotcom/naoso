"""Prompt rendering moved into a shared pure module; this file proves nothing changed.

Two promises are checked. First, `main.build_system_prompt` and its helpers still produce
exactly what the code produced before the move. The reference copy of that old code is pasted
below as text and executed in its own namespace, so it cannot quietly follow the new renderer.
Second, the "full protected" mode hands the owner's text through untouched (no strip, no cap).

Every path the app reads is pointed at a throwaway folder and main is never started.
"""

from _paths import ROOT, SERVER  # noqa: F401
import copy
import importlib.util
import os
import re
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='main-rendering-'))
SCRATCH_ENV = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'sessions.sqlite3'),
)
for env_name, leaf in SCRATCH_ENV:
    os.environ[env_name] = str(SCRATCH / leaf)

import main
import memory_control

if importlib.util.find_spec('main_prompt_rendering'):
    import main_prompt_rendering as R
else:
    R = None

# Reference behaviour of the prompt builders from just before they moved into
# main_prompt_rendering. It is kept as text and executed on a copy of main's globals, so it can
# never start following the new renderer by accident. The output is frozen; the code is written
# out again here in its own words. The only intended change since the move is #1349: the owner
# profile is added whether or not include_memory is set.
LEGACY_SOURCE = r'''
def _or_empty(render, *args):
    """Call a block builder; a builder that throws contributes nothing."""
    try:
        return render(*args)
    except Exception:
        return ""


def _fit_memory_index(mem, cap=None):
    """Squeeze the memory index under `cap`, losing whole entries only as the very last step.

    Steps: as is, then descriptions cut to 100 characters, then 60, then title and link only.
    Titles and links stay, so every fact is still reachable in memory/facts/. Only when even
    that is too long are trailing entries dropped, and then their file names are listed.
    """
    limit = cap or MEMORY_INDEX_MAX
    if len(mem) <= limit:
        return mem
    source_lines = mem.split("\n")

    def shorten(desc_limit):
        result = []
        for line in source_lines:
            item = _MEM_ITEM_RE.match(line)
            if item is None:
                result.append(line)
                continue
            head = item.group(1)
            desc = item.group(2).strip()
            if desc and desc_limit is not None:
                if len(desc) > desc_limit:
                    desc = desc[:desc_limit].rstrip() + "…"
                result.append(head + " - " + desc)
            else:
                result.append(head)
        return "\n".join(result)

    for desc_limit in (100, 60, None):
        candidate = shorten(desc_limit)
        if len(candidate) <= limit:
            return candidate + (
                "\n\n> (Descriptions in this index were shortened to fit the context."
                " The full detail of each memory is in its own file under memory/facts/"
                " - read it when needed.)"
            )

    # Entries have to go. Keep the oldest ones at the top, and spend a small budget on naming
    # the rest: a model cannot open a fact file it has never heard of.
    names_budget = min(1200, limit // 5)
    room = limit - 300 - names_budget
    bare = shorten(None).split("\n")
    shown = []
    shown_chars = 0
    shown_items = 0
    for line in bare:
        if shown_chars + len(line) + 1 > room:
            break
        shown.append(line)
        shown_chars += len(line) + 1
        if _MEM_ITEM_RE.match(line):
            shown_items += 1
    hidden_count = sum(1 for line in source_lines if _MEM_ITEM_RE.match(line)) - shown_items

    hidden_names = []
    name_chars = 0
    for line in bare[len(shown):]:
        item = _MEM_ITEM_RE.match(line)
        if item is None:
            continue
        link = re.search(r"\]\(([^)]*)\)", item.group(1))
        if link is None:
            continue
        stem = Path(link.group(1).strip()).stem
        if not stem:
            continue
        if name_chars + len(stem) + 2 > names_budget:
            hidden_names.append("…")
            break
        hidden_names.append(stem)
        name_chars += len(stem) + 2
    listing = ""
    if hidden_names:
        listing = (
            " Their file names: " + ", ".join(hidden_names)
            + ". For any of them, read memory/facts/<name>.md."
        )
    return "\n".join(shown) + (
        f"\n\n> (The index is too long, so {hidden_count} memories are not listed here.{listing}"
        " Read memory/MEMORY.md for the full list, and memory/facts/ for the details.)"
    )


def _usage_section(today):
    """One line on today's measured token use, or nothing when no tokens were counted."""
    if not (today.get("in") or today.get("out")):
        return ""
    cost = f", ~${today.get('cost', 0):.4f}" if today.get("cost") else ""
    return (
        "\n\n# === MỨC DÙNG HÔM NAY (today's usage, measured by Naota) ===\n"
        f"{today.get('in', 0):,} tokens in + {today.get('out', 0):,} tokens out"
        f" over {today.get('turns', 0)} turns{cost}."
        " Naota MEASURES these tokens ITSELF; they are NOT the subscription plan's quota"
        " (most providers do not expose account quotas through the API)."
        " Per-provider detail is in the 'Usage' panel of the dashboard."
    )


def build_system_prompt(brain="brain", include_memory=True, include_skills=True, lang=None,
                        project_id="", session_id=""):
    """Kernel text, owner profile, brain memory, project and session blocks, agentic paths,
    capabilities, skill router, clock with language, and today's usage, in that order."""
    prompt = CLAUDE_MD_PATH.read_text(encoding="utf-8") if CLAUDE_MD_PATH.exists() else ""
    decision = lang if isinstance(lang, lang_mod.LangDecision) else None
    if decision:
        language = decision.lang
    else:
        language = lang_registry.chuan_hoa(lang or "")
    language = language or lang_registry.MAC_DINH

    memory_dir = _brain_memory_dir(brain)
    index_file = memory_dir / "MEMORY.md"
    memory_text = ""
    try:
        if index_file.exists():
            memory_text = index_file.read_text(encoding="utf-8")
    except Exception:
        memory_text = ""
    prompt += memory_control.profile_block()
    if include_memory and memory_text.strip():
        prompt += (
            "\n\n# === BỘ NHỚ DÀI HẠN (long-term memory, preloaded) ===\n"
            + _fit_memory_index(memory_text)
        )
    if not memory_control.learning_enabled(memory_dir):
        prompt += memory_control.LEARNING_OFF_NOTE
    if project_id:
        prompt += _or_empty(_project_block, project_id)
    if session_id:
        prompt += _or_empty(_session_block, session_id)
        prompt += _naota_core_block(session_id)

    root = _brain_root(brain)
    system_sync.ensure_synced(root)
    # Mirroring skills to disk is independent of include_skills, which only decides whether the
    # router text goes into the prompt.
    _or_empty(system_sync.mirror_skills, root)
    agentic_lines = [
        f"Vault root: {root}",
        f"- AGENT: create/edit at `{_agents_dir(brain)}/<slug>.md`",
        f"- WORKFLOW: create/edit at `{_workflows_dir(brain)}/<slug>.md`",
        "- LOOP (an endlessly repeating task): create/edit at"
        f" `{Path(root) / 'Naota' / 'loops'}/<slug>.md`",
        f"- SKILL: create/edit at `{_skills_dir(brain)}/<slug>/SKILL.md`"
        " (mirrored to .claude/skills by itself for native Claude)",
        "- OTHER FILES (articles, reports, drafts, data): write them INSIDE the vault root"
        f" above with an ABSOLUTE path `{root}/<folder>/<file name>`. NEVER write relative to"
        " the working directory and never outside the vault: a file outside the vault does not"
        " show on the Files page and is lost on update. In your answer, link with a path"
        " RELATIVE to the vault root (e.g. `posts/post-1.txt`), do NOT use the `file://` scheme"
        " and do not encode %20 even if the harness says otherwise (the chat and Telegram cannot"
        " open those), and link ONLY to files actually written. When counting or listing files"
        ' (e.g. "how many posts are left"), list the folder again with a tool right then; do'
        " not recall it from an earlier turn.",
        "When the user asks to create/edit an agent, workflow or loop from chat, write the .md"
        " file in the right format (see 'Creating/editing Agents and Workflows from chat' and"
        " 'Orchestration' in the system prompt) at the ABSOLUTE PATH above. The Agents,"
        " Workflows and Recurring pages pick up the new file by themselves.",
    ]
    prompt += (
        "\n\n# === LỚP AGENTIC (agentic layer: the working vault) ===\n"
        + "\n".join(agentic_lines)
    )
    if _resonance_turn_enabled(root):
        prompt += "\n- " + _RESONANCE_GOAL_HINT

    # One scan of the skill tree feeds both blocks below; None lets each block scan for itself.
    try:
        scanned = skill_router.list_skills(root, language)
    except Exception:
        scanned = None
    prompt += _or_empty(_naota_capability_summary, brain, scanned)
    if include_skills:
        prompt += _or_empty(_skill_router_block, brain, root, scanned)

    # Language and clock go last, nearest to where the model starts writing.
    prompt += "\n\n# === BÂY GIỜ ===\n" + context_compiler.dong_ho(lang=language)
    prompt += lang_mod.khoi_ngon_ngu(
        decision or lang_mod.LangDecision(language, "default", 1.0, True)
    )
    try:
        prompt += _usage_section(usage_store.summary().get("today", {}).get("total", {}))
    except Exception:
        pass
    return prompt


def _naota_capability_summary(brain, skills=None):
    """Short live list of agents, skill groups, workflows, the latest run, loops and plugins."""
    try:
        caps = _gather_capabilities(brain, skills)
    except Exception:
        return ""
    if not any(caps.values()):
        return ""
    out = [
        "\n\n# === NĂNG LỰC NAOTA HIỆN CÓ (current capabilities:"
        " details and triggers in `Naota/index.md`) ==="
    ]
    if caps["agents"]:
        out.append("Agents: " + ", ".join(agent["name"] for agent in caps["agents"][:30]))
    if caps["skills"]:
        enabled = [skill for skill in caps["skills"] if skill["enabled"]]
        group_names = sorted({skill["group"] for skill in enabled})
        out.append(f"Skills: {len(enabled)} skills (groups: {', '.join(group_names[:12])})")
    if caps["workflows"]:
        active = [flow["name"] for flow in caps["workflows"][:20] if flow["status"] == "active"]
        out.append("Workflows: " + ", ".join(active))
    last_run = _dong_lan_chay_gan_nhat(brain)
    if last_run:
        out.append(last_run)
    if caps["loops"]:
        states = [
            f"{loop['name']}({'on' if loop['enabled'] else 'off'})" for loop in caps["loops"][:20]
        ]
        out.append("Loops: " + ", ".join(states))
    loaded = [plugin for plugin in caps.get("plugins", []) if plugin.get("loaded")]
    if loaded:
        tools = [tool for plugin in loaded for tool in plugin.get("tools", [])]
        line = "Plugins running: " + ", ".join(plugin["name"] for plugin in loaded[:12])
        if tools:
            line += f" (tool: {', '.join(tools[:12])})"
        out.append(line)
    out.append("Before creating a new capability, check this index so you do not duplicate one.")
    return "\n".join(out)


def _skill_router_block(brain, root, skills=None):
    """Every enabled skill by slug, grouped in a fixed order, then how to load one.
    Descriptions are left to the per-turn suggestions."""
    if skills is None:
        enabled = skill_router.list_enabled_meta(root)
    else:
        enabled = [meta for meta in skills if meta.get("enabled")]
    if not enabled:
        return ""
    folder = skill_router.skills_base(root, canonical=True)

    def sort_key(meta):
        return (str(meta.get("group") or "").casefold(), str(meta.get("slug") or "").casefold())

    by_group = {}
    for meta in sorted(enabled, key=sort_key):
        label = str(meta.get("group") or "").strip() or "General"
        by_group.setdefault(label, []).append(str(meta.get("slug") or ""))
    lines = [
        "\n\n# === SKILL KHẢ DỤNG (skill router: works on EVERY engine) ===",
        f"{len(enabled)} skills, named by group"
        " (slug only; descriptions come with the turn's suggestions):",
    ]
    budget = skill_router.SKILL_LIST_CHAR_BUDGET
    spent = 0
    skipped = 0
    for label, slugs in by_group.items():
        fitting = []
        for slug in slugs:
            if spent + len(slug) + 2 > budget:
                skipped += 1
                continue
            fitting.append(slug)
            spent += len(slug) + 2
        if fitting:
            lines.append(f"- {label}: " + ", ".join(fitting))
    if skipped:
        lines.append(
            f"…(+{skipped} more skills not named here; `naota_use_skill(find=...)` finds them)"
        )
    lines.append(
        'HOW TO USE: a turn may open with "[Skills that may fit this request...": the skills'
        " Naota ranked best for it, with their whole description. When the request MATCHES a"
        " skill (there, or by its name here), LOAD it and FOLLOW it - call tool"
        " `naota_use_skill(name=<slug>)` if the engine has it; otherwise open"
        f" `{folder}/<slug>/SKILL.md` with a file-reading tool and follow its instructions."
        " To find a skill for a job no suggestion covers, `naota_use_skill(find=<what you need>)`"
        " searches every skill by its whole description. Load one only on a real match, never"
        " indiscriminately."
    )
    return "\n".join(lines)
'''
PROFILE_HEADER = (
    '\n\n# === HỒ SƠ NGƯỜI DÙNG (user profile: every brain, written by the user) ===\n'
    "How the user wants to be addressed, and the language, layout and level of detail they want. The brain's own "
    'memory below wins where the two differ.\n'
)
MEMORY_HEADER = '\n\n# === BỘ NHỚ DÀI HẠN (long-term memory, preloaded) ===\n'
PROJECT_HEADER = '\n\n# === HƯỚNG DẪN RIÊNG CỦA PROJECT: {} ===\n'

# Owner text padded with CRLF and spaces on both ends and long enough to blow every cap.
PADDED_PROFILE = ' \r\n' + 'Owner preference. ' * 500 + 'TAIL\r\n '
PADDED_PROJECT = ' \r\n' + 'Project rule. ' * 500 + 'TAIL\r\n '

# Collaborator blocks of build_system_prompt replaced by short markers whose order is easy to see.
BLOCK_STUBS = {
    '_project_block': '\n<PROJECT RULES>',
    '_session_block': '\n<SESSION ASSET REFERENCES>',
    '_naota_core_block': '\n<CORE ROLE>',
}
DEFAULT_USAGE = {'in': 1234, 'out': 67, 'turns': 3, 'cost': 0.25}


def load_legacy():
    """Execute LEGACY_SOURCE on a copy of main's globals and return the resulting namespace."""
    namespace = dict(vars(main))
    namespace['_MEM_ITEM_RE'] = re.compile(r'^(\s*-\s*\[[^\]]*\]\([^)]*\))\s*[-–-]?\s*(.*)$')
    exec(compile(LEGACY_SOURCE, '<frozen-pre-extraction-main>', 'exec'), namespace)
    return namespace


def skill_entry(slug, name, description, group, enabled=True):
    return {
        'slug': slug,
        'name': name,
        'description': description,
        'group': group,
        'enabled': enabled,
    }


class MainRenderingTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(R, 'The shared pure main renderer is not implemented')
        self.brain = Path(tempfile.mkdtemp(prefix='brain-', dir=SCRATCH))
        self.memory = self.brain / 'memory'
        self.memory.mkdir()
        self.kernel = self.brain / 'kernel.md'
        self.kernel.write_text('KERNEL: owner scope wins.\n', encoding='utf-8')
        self.write_memory('- [Rule](facts/rule.md) - Owner rule.\n')
        memory_control._profile_path().write_text('  Use anh/em.\n', encoding='utf-8')
        self.skills = [
            skill_entry('mail', 'Email', 'Write\nemail', 'Writing'),
            skill_entry('disabled', 'Disabled', 'Hidden', 'Other', enabled=False),
        ]
        self.caps = {
            'agents': [{'name': 'Editor'}],
            'skills': copy.deepcopy(self.skills),
            'workflows': [{'name': 'Review', 'status': 'active'}],
            'loops': [{'name': 'Daily', 'enabled': False}],
            'plugins': [{'name': 'Clock', 'loaded': True, 'tools': ['naota_now']}],
        }

    def write_memory(self, text):
        (self.memory / 'MEMORY.md').write_text(text, encoding='utf-8')

    def isolate_main(self, *, caps=None, resonance=False, usage=None):
        """Patch every outside dependency of build_system_prompt for the rest of the test."""
        captured_caps = self.caps if caps is None else caps
        brain = self.brain
        replacements = {
            'CLAUDE_MD_PATH': self.kernel,
            '_brain_memory_dir': lambda name: self.memory,
            '_brain_root': lambda name: str(brain),
            '_agents_dir': lambda name: brain / 'agents',
            '_workflows_dir': lambda name: brain / 'workflows',
            '_skills_dir': lambda name: brain / 'skills',
            '_resonance_turn_enabled': lambda name: resonance,
            '_gather_capabilities': lambda name, skills=None: copy.deepcopy(captured_caps),
            '_dong_lan_chay_gan_nhat': lambda name: 'Latest run: Review.',
        }
        for attribute, marker in BLOCK_STUBS.items():
            replacements[attribute] = lambda key, marker=marker: marker
        today_total = DEFAULT_USAGE if usage is None else usage

        stack = ExitStack()
        for attribute, value in replacements.items():
            stack.enter_context(patch.object(main, attribute, value))
        for target, attribute, value in (
            (main.system_sync, 'ensure_synced', lambda root: None),
            (main.system_sync, 'mirror_skills', lambda root: None),
            (main.skill_router, 'list_skills', lambda root, lang='': copy.deepcopy(self.skills)),
            (main.context_compiler, 'dong_ho', lambda lang='': '10:15, fixed clock'),
            (main.usage_store, 'summary', lambda: {'today': {'total': today_total}}),
            (memory_control, 'learning_enabled', lambda path: False),
        ):
            stack.enter_context(patch.object(target, attribute, value))
        self.addCleanup(stack.close)
        return stack

    def build_both(self, legacy, **kwargs):
        """The production prompt and the frozen legacy prompt for the same arguments."""
        return (
            main.build_system_prompt(str(self.brain), **kwargs),
            legacy(str(self.brain), **kwargs),
        )

    def router_both(self, legacy):
        brain = str(self.brain)
        return (
            main._skill_router_block(brain, brain, self.skills),
            legacy(brain, brain, self.skills),
        )

    # -- build_system_prompt against the frozen copy ------------------------------------------

    def test_prompt_equals_legacy_for_every_flag_and_language(self):
        self.isolate_main()
        legacy = load_legacy()['build_system_prompt']
        languages = ('vi', 'en', main.lang_mod.LangDecision('en', 'setting', 1.0, True))
        for with_memory in (False, True):
            for with_skills in (False, True):
                for language in languages:
                    with self.subTest(memory=with_memory, skills=with_skills, language=language):
                        current, frozen = self.build_both(
                            legacy,
                            include_memory=with_memory,
                            include_skills=with_skills,
                            lang=language,
                            project_id='project-1',
                            session_id='session-1',
                        )
                        self.assertEqual(current, frozen)

    def test_blocks_stay_in_order_and_learning_off_note_survives_without_memory(self):
        self.isolate_main(resonance=True)
        prompt = main.build_system_prompt(
            str(self.brain), project_id='project-1', session_id='session-1'
        )
        # Expected top to bottom order of the prompt sections.
        sections = [
            'KERNEL:',
            'HỒ SƠ NGƯỜI DÙNG',
            'BỘ NHỚ DÀI HẠN',
            'GHI NHỚ MỚI ĐANG TẮT',
            '<PROJECT RULES>',
            '<SESSION ASSET REFERENCES>',
            '<CORE ROLE>',
            'LỚP AGENTIC',
            main._RESONANCE_GOAL_HINT,
            'NĂNG LỰC NAOTA HIỆN CÓ',
            'SKILL KHẢ DỤNG',
            'BÂY GIỜ',
            'NGÔN NGỮ',
            'MỨC DÙNG HÔM NAY',
        ]
        positions = [prompt.index(section) for section in sections]
        self.assertEqual(positions, sorted(prompt.index(section) for section in sections))

        # The profile no longer depends on include_memory; the brain's own memory still does.
        no_memory = main.build_system_prompt(str(self.brain), include_memory=False)
        self.assertIn('Use anh/em', no_memory)
        self.assertLess(
            no_memory.index('HỒ SƠ NGƯỜI DÙNG'), no_memory.index('GHI NHỚ MỚI ĐANG TẮT')
        )
        self.assertNotIn('Owner rule.', no_memory)
        self.assertIn('GHI NHỚ MỚI ĐANG TẮT', no_memory)

    def test_over_cap_profile_and_memory_are_still_cut_like_before(self):
        self.isolate_main()
        memory_control._profile_path().write_text(
            'PROFILE-' * 900 + 'PROFILE TAIL', encoding='utf-8'
        )
        self.write_memory(
            '\n'.join(
                f'- [Owner {i}](facts/owner-{i}.md) - ' + 'details ' * 100 for i in range(100)
            )
        )
        with patch.object(main, 'MEMORY_INDEX_MAX', 1000):
            legacy = load_legacy()['build_system_prompt']
            current, frozen = self.build_both(legacy)
            self.assertEqual(current, frozen)
        self.assertNotIn('PROFILE TAIL', current)
        self.assertIn('The index is too long', current)

    # -- profile block --------------------------------------------------------------------------

    def test_default_profile_matches_memory_control_and_its_cap(self):
        trimmed = PADDED_PROFILE.strip()[: memory_control.PROFILE_MAX]
        with patch.object(memory_control, 'read_profile', return_value=trimmed):
            self.assertEqual(R.render_profile_block(PADDED_PROFILE), memory_control.profile_block())
        self.assertEqual(
            R.render_profile_block('  Rule.\n', profile_max=4), PROFILE_HEADER + 'Rule'
        )
        self.assertEqual(R.render_profile_block('\r\n \t'), '')

    def test_protected_profile_keeps_the_padding_and_the_tail(self):
        self.assertEqual(
            R.render_profile_block(PADDED_PROFILE, preserve_full_protected=True),
            PROFILE_HEADER + PADDED_PROFILE,
        )
        self.assertNotIn('TAIL', R.render_profile_block(PADDED_PROFILE))
        self.assertEqual(
            R.render_profile_block('Rule'),
            R.render_profile_block('Rule', preserve_full_protected=True),
        )

    def test_profile_block_cuts_once_and_does_not_strip_again_afterwards(self):
        # The cap lands right after a space; a second strip would eat it.
        stored = 'X' * (memory_control.PROFILE_MAX - 1) + ' ' + 'beyond cap'
        memory_control._profile_path().write_text(stored, encoding='utf-8')
        self.assertEqual(
            memory_control.profile_block(), PROFILE_HEADER + stored[: memory_control.PROFILE_MAX]
        )

    def test_protected_mode_keeps_text_made_only_of_whitespace(self):
        blank = ' \r\n\t'
        self.assertEqual(
            R.render_profile_block(blank, preserve_full_protected=True),
            PROFILE_HEADER + blank,
        )
        self.assertEqual(
            R.render_memory_block(blank, memory_cap=1, preserve_full_protected=True),
            MEMORY_HEADER + blank,
        )
        self.assertEqual(
            R.render_project_instructions(
                'P', blank, instructions_max=1, preserve_full_protected=True
            ),
            '\n\n# === HƯỚNG DẪN RIÊNG CỦA PROJECT: P ===\n' + blank,
        )

    # -- memory block -------------------------------------------------------------------------

    def test_memory_fit_walks_through_every_legacy_shrinking_step(self):
        self.isolate_main()
        legacy_fit = load_legacy()['_fit_memory_index']
        index = '# Memory\n' + '\n'.join(
            f'- [Owner {i}](facts/owner-{i}.md) - ' + 'long detail ' * 30 for i in range(90)
        )
        # From "fits as is" down to "lines must be dropped".
        for cap in (100000, 18000, 10000, 5000, 1200):
            with self.subTest(cap=cap):
                self.assertEqual(R.fit_memory_index(index, cap), legacy_fit(index, cap))
                self.assertEqual(
                    R.render_memory_block(index, memory_cap=cap),
                    MEMORY_HEADER + legacy_fit(index, cap),
                )
        self.assertEqual(R.render_memory_block(' \r\n', memory_cap=1), '')

    def test_protected_memory_keeps_the_final_owner_rule(self):
        rules = '\r\n'.join(
            f'- [Rule {i}](facts/rule-{i}.md) - ' + 'long detail ' * 30 for i in range(90)
        )
        index = '\r\n' + rules + '\r\nTAIL OWNER RULE\r\n'
        self.assertEqual(
            R.render_memory_block(index, memory_cap=100, preserve_full_protected=True),
            MEMORY_HEADER + index,
        )
        self.assertNotIn('TAIL OWNER RULE', R.render_memory_block(index, memory_cap=100))
        self.assertEqual(
            R.render_memory_block('Rule', memory_cap=100),
            R.render_memory_block('Rule', memory_cap=100, preserve_full_protected=True),
        )

    # -- project instructions -----------------------------------------------------------------

    def test_project_instructions_capped_by_default_and_raw_when_protected(self):
        name = 'Owner Project'
        header = PROJECT_HEADER.format(name)

        def render(text, **extra):
            return R.render_project_instructions(name, text, instructions_max=100, **extra)

        self.assertEqual(render(PADDED_PROJECT), header + PADDED_PROJECT.strip()[:100])
        self.assertEqual(
            render(PADDED_PROJECT, preserve_full_protected=True), header + PADDED_PROJECT
        )
        self.assertEqual(render(' \r\n'), '')
        self.assertEqual(render('Rule'), render('Rule', preserve_full_protected=True))

    def test_project_block_reuses_the_shared_renderer_with_the_session_cap(self):
        instructions = ' Project instruction. ' * 500

        class FakeStore:
            def get_project_full(self, identifier):
                return {
                    'name': 'Owner Project',
                    'instructions': instructions,
                    'files': [],
                    'links': [],
                }

        with patch.object(main, 'get_store', return_value=FakeStore()):
            self.assertEqual(
                main._project_block('project-1'),
                R.render_project_instructions(
                    'Owner Project',
                    instructions,
                    instructions_max=main.sessions.PROJECT_INSTRUCTIONS_MAX,
                ),
            )

    # -- capability summary and skill router --------------------------------------------------

    def test_capability_summary_keeps_its_caps_and_lists_only_loaded_plugins(self):
        self.isolate_main()
        caps = {
            'agents': [{'name': f'Agent-{i}'} for i in range(35)],
            'skills': [{'group': f'Group-{i:02}', 'enabled': i % 2 == 0} for i in range(30)],
            'workflows': [
                {'name': f'Workflow-{i}', 'status': 'active' if i % 2 else 'draft'}
                for i in range(25)
            ],
            'loops': [{'name': f'Loop-{i}', 'enabled': bool(i % 2)} for i in range(24)],
            'plugins': [
                {'name': f'Plugin-{i}', 'loaded': i % 2 == 0, 'tools': [f'tool-{i}']}
                for i in range(30)
            ],
        }
        legacy = load_legacy()['_naota_capability_summary']
        with patch.object(main, '_gather_capabilities', return_value=caps):
            legacy.__globals__['_gather_capabilities'] = main._gather_capabilities
            frozen = legacy(str(self.brain))
        summary = R.render_capability_summary(caps, 'Latest run: Review.')
        self.assertEqual(summary, frozen)
        self.assertIn('Agent-29', summary)
        self.assertNotIn('Agent-30', summary)
        self.assertNotIn('Plugin-1,', summary)
        self.assertEqual(R.render_capability_summary({key: [] for key in caps}, 'Latest run'), '')

    def test_router_lists_slugs_by_group_and_leaves_descriptions_out(self):
        self.isolate_main()
        metas = [
            {'slug': 'zeta', 'name': 'Zeta', 'description': 'First\nsecond', 'group': 'Marketing'},
            {'slug': 'alpha', 'name': 'Alpha', 'description': 'X' * 900, 'group': 'AI'},
            {'slug': 'beta', 'name': 'Beta', 'description': 'Y', 'group': 'marketing'},
        ]
        untouched = copy.deepcopy(metas)
        block = R.render_skill_router(
            metas, skills_dir='/captured/skills', hidden_count=3, description_max=10
        )
        self.assertIn('6 skills, named by group', block)
        self.assertIn('- AI: alpha', block)
        self.assertNotIn('X' * 20, block)
        self.assertNotIn('First', block)
        self.assertLess(block.index('- AI: alpha'), block.index('zeta'))
        self.assertIn('…(+3 more skills', block)
        self.assertIn('`/captured/skills/<slug>/SKILL.md`', block)
        self.assertIn('naota_use_skill(find=', block)
        self.assertEqual(metas, untouched)
        self.assertEqual(R.render_skill_router([], skills_dir='/skills'), '')
        tight = R.render_skill_router(metas, skills_dir='/s', char_budget=8)
        self.assertIn('- AI: alpha', tight)
        self.assertIn('…(+2 more skills', tight)

    def test_router_ignores_usage_stats_and_equals_legacy_with_and_without_a_budget(self):
        self.isolate_main()
        self.skills = [skill_entry(f'skill-{i:02}', f'Skill {i}', 'Do work', 'G') for i in range(8)]
        # A pinned, heavily used skill must not jump the queue.
        usage_dir = self.brain / 'Naota'
        usage_dir.mkdir()
        (usage_dir / 'skill-usage.json').write_text(
            '{"skill-07":{"pinned":true,"use_count":9}}', encoding='utf-8'
        )
        legacy = load_legacy()['_skill_router_block']
        block, frozen = self.router_both(legacy)
        self.assertEqual(block, frozen)
        self.assertIn('- G: ' + ', '.join(f'skill-{i:02}' for i in range(8)), block)
        with patch.object(main.skill_router, 'SKILL_LIST_CHAR_BUDGET', 30):
            trimmed, frozen_trimmed = self.router_both(legacy)
            self.assertEqual(trimmed, frozen_trimmed)
        self.assertIn('skill-00', trimmed)
        self.assertNotIn('skill-07', trimmed)
        self.assertIn('…(+5 more skills', trimmed)

    def test_router_still_explains_how_to_find_skills_when_none_fit_the_budget(self):
        self.isolate_main()
        with patch.object(main.skill_router, 'SKILL_LIST_CHAR_BUDGET', 0):
            legacy = load_legacy()['_skill_router_block']
            block, frozen = self.router_both(legacy)
            self.assertEqual(block, frozen)
        self.assertIn('…(+1 more skills', block)
        self.assertIn('HOW TO USE', block)

    # -- clock, language and usage ------------------------------------------------------------

    def test_clock_language_and_usage_lines(self):
        self.assertEqual(
            R.render_clock_language('FIXED CLOCK', '\nLANGUAGE'),
            '\n\n# === BÂY GIỜ ===\nFIXED CLOCK\nLANGUAGE',
        )
        # Nothing counted yet means no usage section at all, even with a cost on record.
        self.assertEqual(R.render_usage_block({}), '')
        self.assertEqual(R.render_usage_block({'in': 0, 'out': 0, 'turns': 2, 'cost': 3.0}), '')
        expected = (
            "\n\n# === MỨC DÙNG HÔM NAY (today's usage, measured by Naota) ===\n"
            '1,234 tokens in + 5 tokens out over 2 turns, ~$0.1200. Naota MEASURES these tokens ITSELF; they '
            "are NOT the subscription plan's quota (most providers do not expose account quotas through the "
            "API). Per-provider detail is in the 'Usage' panel of the dashboard."
        )
        self.assertEqual(
            R.render_usage_block({'in': 1234, 'out': 5, 'turns': 2, 'cost': 0.12}), expected
        )
        self.assertNotIn('~$', R.render_usage_block({'out': 1, 'cost': 0}))
        self.assertNotIn('~$', R.render_usage_block({'in': 1, 'cost': None}))

    def test_renderers_are_pure(self):
        """No file access, no data source calls, no changes to what they are given."""
        caps_before = copy.deepcopy(self.caps)
        io_blocked = AssertionError('renderer attempted IO')
        with (
            patch('builtins.open', side_effect=io_blocked),
            patch.object(Path, 'open', side_effect=io_blocked),
            patch.object(os, 'open', side_effect=io_blocked),
        ):
            R.render_profile_block('Rule')
            R.render_memory_block('Memory', memory_cap=100)
            R.render_project_instructions('Project', 'Rule', instructions_max=100)
            paths_block = R.render_agentic_paths(
                '/brain', '/brain/agents', '/brain/workflows', '/brain/Naota/loops', '/brain/skills'
            )
            R.render_capability_summary(self.caps)
            R.render_skill_router([], skills_dir='/brain/skills')
            R.render_clock_language('clock', 'language')
            R.render_usage_block({'in': 1})
        self.assertEqual(self.caps, caps_before)
        self.assertIn('Vault root: /brain', paths_block)
        self.assertIn('`/brain/workflows/<slug>.md`', paths_block)
        self.assertIn('`/brain/skills/<slug>/SKILL.md`', paths_block)


if __name__ == '__main__':
    unittest.main()
