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

# The old production functions, copied verbatim right before they were split out.
LEGACY_SOURCE = r'''
def _fit_memory_index(mem: str, cap: int = None) -> str:
    """Ép chỉ mục bộ nhớ xuống dưới trần mà KHÔNG làm mất ký ức nào cho tới phút chót.

    Hạ dần theo bậc: giữ nguyên -> rút mô tả còn 100 ký tự -> còn 60 -> chỉ còn tiêu đề+link
    -> (cùng lắm) cắt bớt dòng kèm lời chỉ đường. Rút mô tả KHÔNG mất năng lực nhớ: tiêu đề và
    đường dẫn file vẫn còn nguyên, chi tiết đầy đủ vẫn nằm trong memory/facts/*.md và đọc được
    bất cứ lúc nào. Mất hẳn dòng mới là mất trí nhớ, nên đó là bậc CUỐI.
    """
    cap = cap or MEMORY_INDEX_MAX
    if len(mem) <= cap:
        return mem
    lines = mem.split("\n")

    def rebuild(desc_cap):
        out = []
        for l in lines:
            m = _MEM_ITEM_RE.match(l)
            if not m:
                out.append(l)
                continue
            head, desc = m.group(1), m.group(2).strip()
            if not desc:
                out.append(head)
            elif desc_cap is None:
                out.append(head)
            elif len(desc) <= desc_cap:
                out.append(f"{head} - {desc}")
            else:
                out.append(f"{head} - {desc[:desc_cap].rstrip()}…")
        return "\n".join(out)

    for desc_cap in (100, 60, None):
        got = rebuild(desc_cap)
        if len(got) <= cap:
            note = ("\n\n> (Descriptions in this index were shortened to fit the context. The full detail of "
                    "each memory is in its own file under memory/facts/ - read it when needed.)")
            return got + note

    # Bậc cuối: buộc phải bỏ bớt dòng. Giữ các dòng ĐẦU (ký ức nền tảng ghi sớm nhất) và nói rõ
    # còn bao nhiêu, kèm đường đọc tiếp - đừng để mất im lặng.
    # also NAME the hidden memories (file names only, within a small budget). A model
    # cannot look up a memory it does not know exists: with only a count, "who is Lan?" got "I do
    # not know" while facts/lan-em-gai.md sat on disk unread.
    hidden_budget = min(1200, cap // 5)
    kept, total = [], 0
    items = 0
    rebuilt = rebuild(None).split("\n")
    for l in rebuilt:
        if total + len(l) + 1 > cap - 300 - hidden_budget:
            break
        kept.append(l)
        total += len(l) + 1
        if _MEM_ITEM_RE.match(l):
            items += 1
    con_lai = sum(1 for l in lines if _MEM_ITEM_RE.match(l)) - items
    names = []
    used = 0
    for l in rebuilt[len(kept):]:
        m = _MEM_ITEM_RE.match(l)
        link = re.search(r"\]\(([^)]*)\)", m.group(1)) if m else None
        if not link:
            continue
        slug = Path(link.group(1).strip()).stem
        if not slug:
            continue
        if used + len(slug) + 2 > hidden_budget:
            names.append("…")
            break
        names.append(slug)
        used += len(slug) + 2
    ten = (f" Their file names: {', '.join(names)}. For any of them, read memory/facts/<name>.md."
           if names else "")
    return "\n".join(kept) + (
        f"\n\n> (The index is too long, so {con_lai} memories are not listed here.{ten} "
        "Read memory/MEMORY.md for the full list, and memory/facts/ for the details.)")

def build_system_prompt(brain: str = "brain", include_memory: bool = True,
                        include_skills: bool = True,
                        lang: "lang_mod.LangDecision | str | None" = None,
                        project_id: str = "", session_id: str = "") -> str:
    """CLAUDE.md + nạp MEMORY.md của vault đang chọn → Naota luôn nhớ ngữ cảnh.

    `project_id`: hội thoại đang nằm trong project nào. Có thì ghép thêm hướng dẫn riêng +
    danh sách tài liệu của project đó (xem `_project_block`).
    `session_id`: cuộc trò chuyện đang chạy. Có thì ghép thêm tài liệu & link người dùng tự
    gắn vào ĐÚNG cuộc đó (xem `_session_block`)."""
    base = CLAUDE_MD_PATH.read_text(encoding="utf-8") if CLAUDE_MD_PATH.exists() else ""
    # Chốt ngôn ngữ NGAY đầu hàm: khối NGÔN NGỮ ở cuối cần nó, mà danh sách skill ở giữa cũng
    # cần (mô tả skill là bề mặt ĐỐI CHIẾU với câu người dùng vừa gõ, nên nó phải cùng thứ
    # tiếng với câu đó thì định tuyến mới sắc).
    _lq = lang if isinstance(lang, lang_mod.LangDecision) else None
    _lma = (_lq.lang if _lq else lang_registry.chuan_hoa(lang or "")) or lang_registry.MAC_DINH
    idx = _brain_memory_dir(brain) / "MEMORY.md"
    mem = ""
    try:
        if idx.exists():
            mem = idx.read_text(encoding="utf-8")
    except Exception:
        mem = ""
    # 0.188.0: the person's own profile (every brain) BEFORE the brain's memory, which wins where they differ.
    # #1349 (the one deliberate change to this oracle since extraction): the profile no longer hangs on
    # `include_memory`, so it reaches the model at the token-saving levels too.
    base += memory_control.profile_block()
    if include_memory and mem.strip():
        base += "\n\n# === BỘ NHỚ DÀI HẠN (long-term memory, preloaded) ===\n" + _fit_memory_index(mem)
    if not memory_control.learning_enabled(_brain_memory_dir(brain)):
        base += memory_control.LEARNING_OFF_NOTE
    # Ngay sau bộ nhớ, TRƯỚC lớp agentic: hướng dẫn project là luật hành xử, phải đứng cùng
    # khu với CLAUDE.md và MEMORY.md chứ không lẫn vào khối đường dẫn kỹ thuật bên dưới.
    if project_id:
        try:
            base += _project_block(project_id)
        except Exception:
            pass
    # Ngay sau khối project, vì cùng loại: project là tài liệu của cả NHÓM, cái này là tài
    # liệu của riêng CUỘC đang chạy - hẹp hơn nên đứng sau, gần câu hỏi hơn.
    if session_id:
        try:
            base += _session_block(session_id)
        except Exception:
            pass
        base += _naota_core_block(session_id)
    # Đường dẫn lớp Agentic của vault đang làm việc (để Naota tạo agent/workflow/loop qua chat)
    root = _brain_root(brain)
    system_sync.ensure_synced(root)   # brain nào cũng có đủ năng lực hệ thống (1 lần/process, rẻ)
    try:
        # Mirror skills/ → .claude/skills để fork Claude cwd=brain (workflow/loop/learn/lint) nạp
        # native được skill viết giữa phiên (rẻ: cổng chữ ký stat-only bỏ qua nếu cây nguồn
        # không đổi, xem system_sync._mirror_signature - KHÔNG còn so hash nội dung nữa).
        #
        # KHÔNG gắn với include_skills. Cờ đó chỉ nói "có chèn khối ROUTER SKILL vào prompt hay
        # không" - một chuyện về CHỮ. Còn mirror là một tác dụng phụ lên ĐĨA mà Claude Code và
        # Codex dựa vào để tự tìm skill. Gộp hai chuyện làm một thì bật tiết kiệm token cho
        # Claude Code là vô hiệu hoá luôn skill native của nó, mà lỗi đó im lặng hoàn toàn.
        system_sync.mirror_skills(root)
    except Exception:
        pass
    ag, wf = _agents_dir(brain), _workflows_dir(brain)
    lp = Path(root) / "Naota" / "loops"
    sk = _skills_dir(brain)
    base += (
        "\n\n# === LỚP AGENTIC (agentic layer: the working vault) ===\n"
        f"Vault root: {root}\n"
        f"- AGENT: create/edit at `{ag}/<slug>.md`\n"
        f"- WORKFLOW: create/edit at `{wf}/<slug>.md`\n"
        f"- LOOP (an endlessly repeating task): create/edit at `{lp}/<slug>.md`\n"
        f"- SKILL: create/edit at `{sk}/<slug>/SKILL.md` (mirrored to .claude/skills by itself for native Claude)\n"
        f"- OTHER FILES (articles, reports, drafts, data): write them INSIDE the vault root above with an "
        f"ABSOLUTE path `{root}/<folder>/<file name>`. NEVER write relative to the working directory "
        "and never outside the vault: a file outside the vault does not show on the Files page and is "
        "lost on update. In your answer, link with a path RELATIVE to the vault root "
        "(e.g. `posts/post-1.txt`), do NOT use the `file://` scheme and do not encode %20 even if the "
        "harness says otherwise (the chat and Telegram cannot open those), and link ONLY to files "
        "actually written. When counting or listing "
        "files (e.g. \"how many posts are left\"), list the folder again with a tool right then; "
        "do not recall it from an earlier turn.\n"
        "When the user asks to create/edit an agent, workflow or loop from chat, write the .md file in "
        "the right format (see 'Creating/editing Agents and Workflows from chat' and 'Orchestration' in "
        "the system prompt) at the ABSOLUTE PATH above. The Agents, Workflows and Recurring pages pick up "
        "the new file by themselves."
    )
    # Resonance (M2): chỉ brain đã bật mới có dòng này và mới thấy tool naota_goal. CLAUDE.md đã hết ngân sách
    # ký tự, và brain chưa bật thì không được dài thêm chữ nào.
    # Đường tìm tool khác nhau theo engine. Khi engine Claude dựng được server plugin in-process
    # "naota-plugins", hub bị báo bỏ nhóm plugin (X-Naota-No-Plugins), nên naota_search_tools của hub không
    # trả về naota_goal; tool đến model qua namespace mcp__naota-plugins__. Claude Code có hoãn nạp nó sau
    # ToolSearch hay không thì chưa xác minh (lần chạy 1 cho thấy naota_task từng bị hoãn như vậy), nên dòng
    # dưới chỉ nói "chưa nạp thì tìm". Dòng cũ chỉ nêu naota_search_tools (pilot lần 2).
    # Ranh giới bốn loại việc chỉ nằm ở dòng này và mô tả naota_goal: cả hai chỉ có trong lượt của agent đã bật.
    # Mô tả naota_task giữ nguyên để brain tắt tính năng không nhận chỉ dẫn mới (review, P2).
    # A1: theo agent của LƯỢT (ngữ cảnh lượt do host gắn), không theo công tắc brain cũ; chat thường không có dòng này.
    if _resonance_turn_enabled(root):
        base += "\n- " + _RESONANCE_GOAL_HINT
    # Quét cây skill MỘT lần cho cả hai khối dưới. Trước đây _naota_capability_summary
    # gọi list_skills còn _skill_router_block gọi list_enabled_meta (vốn chỉ là list_skills
    # lọc lại), nên cả cây skill bị đi và parse YAML HAI lần mỗi lượt chat - đo được 18ms
    # mỗi lần trên brain 30 skill. Lỗi thì để None và mỗi khối tự quét như cũ.
    # Quét LUÔN, kể cả khi bỏ khối router. Khối "NĂNG LỰC NAOTA HIỆN CÓ" chỉ ĐẾM skill và
    # liệt kê tên nhóm (vài chục ký tự), nên nó không phải chỗ tốn token; nhưng đưa cho nó một
    # danh sách rỗng thì Naota sẽ tự khai là mình không có skill nào - một câu SAI, và sai theo
    # hướng khiến nó đi tạo lại thứ đã có.
    try:
        _skills = skill_router.list_skills(root, _lma)
    except Exception:
        _skills = None
    try:
        base += _naota_capability_summary(brain, _skills)   # chỉ mục năng lực LIVE (mọi engine biết Naota có gì)
    except Exception:
        pass
    try:
        if include_skills:
            base += _skill_router_block(brain, root, _skills)   # ROUTER SKILL đa-engine: list skill + cách gọi
    except Exception:
        pass
    # Đồng hồ. Cùng một dòng với capsule của đường tiết kiệm (context_compiler.dong_ho), để
    # bật hay tắt tiết kiệm thì Naota vẫn biết bây giờ mấy giờ y như nhau. Model không có
    # đồng hồ, và tool `naota_now` thì không phải đường nào cũng phát tool.
    # Khối NGÔN NGỮ + đồng hồ đi CÙNG NHAU và đi CUỐI, sát chỗ model bắt đầu trả lời.
    # Ngôn ngữ đặt ở cuối vì luật càng gần chỗ sinh chữ thì model càng ít trôi; đồng hồ
    # đi kèm vì tên thứ trong tuần cũng phải theo ngôn ngữ đó.
    base += "\n\n# === BÂY GIỜ ===\n" + context_compiler.dong_ho(lang=_lma)
    base += lang_mod.khoi_ngon_ngu(_lq or lang_mod.LangDecision(_lma, "default", 1.0, True))
    try:
        # 1 dòng MỨC DÙNG để Naota TRẢ LỜI được khi user hỏi "token tiêu bao nhiêu" (chi tiết ở panel).
        _t = usage_store.summary().get("today", {}).get("total", {})
        if _t.get("in") or _t.get("out"):
            _c = f", ~${_t.get('cost', 0):.4f}" if _t.get("cost") else ""
            base += (f"\n\n# === MỨC DÙNG HÔM NAY (today's usage, measured by Naota) ===\n"
                     f"{_t.get('in', 0):,} tokens in + {_t.get('out', 0):,} tokens out over "
                     f"{_t.get('turns', 0)} turns{_c}. Naota MEASURES these tokens ITSELF; they are NOT the "
                     f"subscription plan's quota (most providers do not expose account quotas through the "
                     f"API). Per-provider detail is in the 'Usage' panel of the dashboard.")
    except Exception:
        pass
    return base

def _naota_capability_summary(brain: str, skills=None) -> str:
    """Bản LIVE gọn (capped) chèn vào system prompt: để engine nào cũng biết Naota có gì.
    Skill nhiều -> chỉ đếm + nhóm (chi tiết ở Naota/index.md), tránh phình context.
    skills: cây skill đã quét sẵn, xem _gather_capabilities."""
    try:
        c = _gather_capabilities(brain, skills)
    except Exception:
        return ""
    if not any(c.values()):
        return ""
    parts = ["\n\n# === NĂNG LỰC NAOTA HIỆN CÓ (current capabilities: details and triggers in `Naota/index.md`) ==="]
    if c["agents"]:
        parts.append("Agents: " + ", ".join(a["name"] for a in c["agents"][:30]))
    if c["skills"]:
        groups = sorted({s["group"] for s in c["skills"] if s["enabled"]})
        parts.append(f"Skills: {sum(1 for s in c['skills'] if s['enabled'])} skills (groups: {', '.join(groups[:12])})")
    if c["workflows"]:
        parts.append("Workflows: " + ", ".join(w["name"] for w in c["workflows"][:20] if w["status"] == "active"))
    _lc = _dong_lan_chay_gan_nhat(brain)
    if _lc:
        parts.append(_lc)
    if c["loops"]:
        parts.append("Loops: " + ", ".join(f"{l['name']}({'on' if l['enabled'] else 'off'})" for l in c["loops"][:20]))
    live_plugins = [p for p in c.get("plugins", []) if p.get("loaded")]
    if live_plugins:
        tool_names = [t for p in live_plugins for t in p.get("tools", [])]
        parts.append("Plugins running: " + ", ".join(p["name"] for p in live_plugins[:12])
                     + (f" (tool: {', '.join(tool_names[:12])})" if tool_names else ""))
    parts.append("Before creating a new capability, check this index so you do not duplicate one.")
    return "\n".join(parts)

def _skill_router_block(brain: str, root: str, skills=None) -> str:
    """Frozen router : every enabled skill named by slug, by group (fixed order), then how to use them.
    Descriptions reach the model through the turn's suggestions, not this list."""
    metas = ([s for s in skills if s.get("enabled")] if skills is not None
             else skill_router.list_enabled_meta(root))
    if not metas:
        return ""
    sk_dir = skill_router.skills_base(root, canonical=True)
    groups = {}
    for s in sorted(metas, key=lambda s: (str(s.get("group") or "").casefold(), str(s.get("slug") or "").casefold())):
        groups.setdefault(str(s.get("group") or "").strip() or "General", []).append(str(s.get("slug") or ""))
    lines = ["\n\n# === SKILL KHẢ DỤNG (skill router: works on EVERY engine) ===",
             f"{len(metas)} skills, named by group (slug only; descriptions come with the turn's suggestions):"]
    used, cut = 0, 0
    for group, slugs in groups.items():
        shown = []
        for slug in slugs:
            if used + len(slug) + 2 > skill_router.SKILL_LIST_CHAR_BUDGET:
                cut += 1
                continue
            shown.append(slug)
            used += len(slug) + 2
        if shown:
            lines.append(f"- {group}: " + ", ".join(shown))
    if cut:
        lines.append(f"…(+{cut} more skills not named here; `naota_use_skill(find=...)` finds them)")
    lines.append(
        "HOW TO USE: a turn may open with \"[Skills that may fit this request...\": the skills Naota ranked best for "
        "it, with their whole description. When the request MATCHES a skill (there, or by its name here), LOAD it "
        "and FOLLOW it - call tool `naota_use_skill(name=<slug>)` if the engine has it; otherwise open "
        f"`{sk_dir}/<slug>/SKILL.md` with a file-reading tool and follow its instructions. To find a skill for a job "
        "no suggestion covers, `naota_use_skill(find=<what you need>)` searches every skill by its whole description. "
        "Load one only on a real match, never indiscriminately."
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
