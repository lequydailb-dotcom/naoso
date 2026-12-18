"""Skill description caps and the router constants. Run by hand or in CI:

    python tests/run.py skill_caps

No pytest, no network.
Covers the SKILL_DESC_MAX / SKILL_LIST_MAX constants, validate_description (too long,
boilerplate, valid, empty) and the _meta_of fallback sharing the same cap.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import ast
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-capstest-'))

import skill_router  # noqa: E402
import system_sync  # noqa: E402

_fails = []
FRONTMATTER_ORDER = ['name', 'description', 'group', 'origin', 'status', 'created']
LEARNED_DATE = '2026-07-17'


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def server_text(relative):
    return (SERVER / relative).read_text(encoding='utf-8')


def between(relative, start_marker, end_marker):
    """The source between two markers, so only the router-drawing code is inspected."""
    text = server_text(relative)
    start = text.index(start_marker)
    return text[start : text.index(end_marker, start)]


# ---- Constants: 1,024 is the Agent Skills standard; 150 is only the mirror's short form ----
check('SKILL_DESC_MAX = 1024', getattr(skill_router, 'SKILL_DESC_MAX', None) == 1024)
check('SKILL_SUMMARY_MAX = 150', getattr(skill_router, 'SKILL_SUMMARY_MAX', None) == 150)
check(
    'SKILL_LIST_CHAR_BUDGET = 4000 (the names list budget)',
    getattr(skill_router, 'SKILL_LIST_CHAR_BUDGET', None) == 4000,
)

# ---- validate_description ----
validate = skill_router.validate_description
check('description hợp lệ -> None', validate('Chuyển HTML sang file Webcake .pke.') is None)
check('description rỗng -> None (body-fallback lo)', validate('') is None)
check('description None -> None', validate(None) is None)

too_long_reason = validate('x' * 1025)
check('description 1025 ký tự -> bị từ chối', isinstance(too_long_reason, str))
check(
    'lý do từ chối có nêu số ký tự thật', too_long_reason is not None and '1025' in too_long_reason
)
check('lý do từ chối có nêu trần', too_long_reason is not None and '1024' in too_long_reason)
check('description đúng 1024 ký tự -> lọt', validate('x' * 1024) is None)
check(
    'a 300-character description (the old cap refused it) is accepted',
    validate('Viết email chăm sóc. ' * 14) is None,
)

check(
    "bắt boilerplate 'Kích hoạt khi'",
    isinstance(validate('Kích hoạt khi người dùng muốn tạo ảnh'), str),
)
check(
    "bắt boilerplate 'Sử dụng skill này khi'",
    isinstance(validate('Sử dụng skill này khi cần vẽ'), str),
)
check(
    "KHÔNG bắt 'Dùng khi cần' (mở đầu hợp lệ, ngắn)",
    validate('Dùng khi cần tạo ảnh minh hoạ phong cách flat 2D') is None,
)

# ---- _meta_of fallback: the first body line, cut to the short form ----
scratch_brain = Path(tempfile.mkdtemp(prefix='naota-capsbrain-'))
undescribed = scratch_brain / 'skills' / 'khong-co-desc'
undescribed.mkdir(parents=True)
(undescribed / 'SKILL.md').write_text(
    '---\nname: Không mô tả\n---\n' + ('y' * 400) + '\n', encoding='utf-8'
)
listed = skill_router.list_enabled_meta(scratch_brain)
fallback_meta = next((meta for meta in listed if meta['slug'] == 'khong-co-desc'), None)
check('_meta_of fallback trả về skill', fallback_meta is not None)
check(
    'fallback is cut at SKILL_SUMMARY_MAX',
    fallback_meta is not None
    and len(fallback_meta['description']) == skill_router.SKILL_SUMMARY_MAX,
)

# ---- Nothing cuts descriptions where the router is drawn (no second ruler creeping back) ----
hub_router = between(
    'mcp_hub.py', 'metas = skill_router.list_enabled_meta(self.vault_root', '# -- web (API engines'
)
check(
    'mcp_hub: naota_use_skill names skills, it does not carry descriptions',
    'description' not in hub_router,
)
check(
    'mcp_hub: the same fixed order as the system prompt router', 'skill_router_order' in hub_router
)
check('mcp_hub: a budget in characters', 'SKILL_TOOL_NAMES_CHARS' in hub_router)
check(
    'mcp_hub: no longer cut by the old list helpers',
    'cat_theo_ngan_sach' not in hub_router and 'xep_theo_uu_tien' not in hub_router,
)

prompt_router = between('main.py', 'def _skill_router_block', '@app.get("/naota/index")')
check('main: router drawn by main_prompt_rendering', 'render_skill_router' in prompt_router)
check('main: router budget comes from skill_router', 'SKILL_LIST_CHAR_BUDGET' in prompt_router)
check(
    'main: no usage order (it would change the cached prompt)',
    'xep_theo_uu_tien' not in prompt_router,
)


# ---- Lint: every SYSTEM skill fits the cap and has no boilerplate ----
# This keeps the truncated-description bug from coming back through a skill shipped with the
# app. It uses system_sync.SYSTEM_SKILLS_DIR rather than a hardcoded path, and never rglobs the
# whole repo (that would pick up mirrors under brains/ and .claude/worktrees/).
def lint_system_skill(skills_dir, slug):
    meta, _ = skill_router.split_frontmatter(
        (skills_dir / slug / 'SKILL.md').read_text(encoding='utf-8')
    )
    description = meta.get('description', '')
    # A stray colon breaks frontmatter in TWO different ways; both are caught before calling
    # validate_description:
    #  1) 'description: {a: b}' or a nested block makes YAML return a DICT. validate_description
    #     does (desc or "").strip(); a dict is truthy, slips past the `or` and raises
    #     AttributeError, which would kill the loop so later skills go unchecked, the very
    #     failure check()/_fails exist to avoid. isinstance reports it as an ordinary FAIL.
    #  2) 'description: Foo: bar' (unquoted) makes YAML raise; split_frontmatter swallows that
    #     and returns {}, so the description is EMPTY. validate_description accepts empty (POST
    #     /skills has a body fallback), so the lint would pass while the skill lost its whole
    #     description. For a SYSTEM skill empty means broken and is caught separately.
    if not isinstance(description, str):
        check(
            f"skill hệ thống '{slug}' description phải là chuỗi (YAML trả về "
            f'{type(description).__name__} -> frontmatter vỡ, skill mất mô tả lúc chạy; '
            'bọc cả giá trị trong nháy kép)',
            False,
        )
        return
    # Stop on an empty description: validate_description would otherwise print a contradictory
    # 'ok ... description hợp lệ (0 ký tự)' right below the FAIL, and a lint that contradicts
    # itself is a lint people learn to ignore.
    has_description = bool(description.strip())
    check(
        f"skill hệ thống '{slug}' có description không rỗng (rỗng = frontmatter vỡ "
        'hoặc thiếu description; skill hệ thống bắt buộc có mô tả để route được)',
        has_description,
    )
    if not has_description:
        return
    problem = skill_router.validate_description(description)
    suffix = f' → {problem}' if problem else ''
    check(
        f"skill hệ thống '{slug}' description hợp lệ ({len(description)} ký tự)" + suffix,
        problem is None,
    )


system_skills_dir = system_sync.SYSTEM_SKILLS_DIR
check('tìm thấy thư mục skill hệ thống', system_skills_dir.is_dir())
for system_slug in sorted(system_sync.system_skill_slugs()):
    lint_system_skill(system_skills_dir, system_slug)


# ---- POST /skills enforces the cap BEFORE it creates any folder ----
# The property guarded: a request with a bad description is REFUSED and leaves no empty skill
# folder behind. The CI lint above only covers system skills, so nothing else in the suite would
# notice if the API-side guard disappeared.
#
# main.py is parsed, not imported, on purpose: calling the real save_skill would pull the whole
# FastAPI app into the test (heavy, with import side effects). ast.parse reads the file as text,
# builds no app and runs none of its code.
#
# Why AST and not substring matching (do not "simplify" this back): a substring cannot tell
# code from a comment. A commented-out guard still contains 'if desc_err' and
# 'status_code=400', so a substring check stays green after the guard is dead, which is exactly
# the regression to catch. No number of extra strings fixes that; the syntax tree must be read.
# AST is also immune to `_save.index(...)` landing on the FIRST mention of the function name
# (a docstring naming it would shift the scanned region).
#
# An INVERTED guard (`if not desc_err: return ...`) is deliberately treated as broken: it would
# accept bad descriptions and refuse good ones. The If test must be the BARE name `desc_err`, so
# the inverted form does not match, no guard is found, and the check fails. That is intended.
#
# Limits, stated plainly: this is a static STRUCTURE check. It proves the guard has the right
# shape in the right place (a statement in save_skill's body, branching on validate_description's
# result, returning 400, before mkdir). It does not run the endpoint, so it cannot see
# (1) dead code in general (the two "top level only" rules below block the usual forms,
# `if False:` and an uncalled nested function, but static analysis cannot find every dead path),
# (2) validate_description mocked or redefined elsewhere, or (3) another disk write slipped in
# ahead of the guard. validate_description's own behaviour is covered by the checks above.
def returns_400_directly(if_node):
    """True when the branch body has `return SomeCall(..., status_code=400)` at its top level.

    Only if_node.body is scanned, deliberately not ast.walk: a return buried in `if False:` or
    in a nested function exists in the tree but never runs, a guard in name only that would let
    a bad request fall through to mkdir.
    """
    for statement in if_node.body:
        if not isinstance(statement, ast.Return) or not isinstance(statement.value, ast.Call):
            continue
        for keyword in statement.value.keywords:
            value = keyword.value
            if (
                keyword.arg == 'status_code'
                and isinstance(value, ast.Constant)
                and value.value == 400
            ):
                return True
    return False


def is_description_error_assignment(node):
    """`description_error = <something>.validate_description(...)`."""
    return (
        isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == 'validate_description'
        and any(
            isinstance(target, ast.Name) and target.id == 'description_error'
            for target in node.targets
        )
    )


def is_live_guard(node):
    """`if description_error:` (bare name) whose body returns 400 at its top level."""
    return (
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == 'description_error'
        and returns_400_directly(node)
    )


def check_save_skill_guard(save_skill):
    # The validate_description result must be assigned to description_error, so the guard below
    # really branches on the check's outcome and not on some unrelated variable of the same name.
    assignments = [node for node in ast.walk(save_skill) if is_description_error_assignment(node)]
    check(
        'POST /skills gọi validate_description và gán vào description_error (AST, không tính '
        'chú thích)',
        bool(assignments),
    )
    # Only the function's own body is scanned, not ast.walk: walk enters every branch and nested
    # scope with no idea whether the code is reachable. A guard nested in `if False:` or moved
    # into an uncalled helper still "exists" to walk while a bad description falls through to
    # mkdir. A real guard must be a statement of the body, level with mkdir.
    guards = [node for node in save_skill.body if is_live_guard(node)]
    check(
        "POST /skills có chốt chặn SỐNG 'if description_error: return ...400' ngay ở thân hàm "
        "(AST - trượt check này nếu chốt bị comment lại, bị đảo thành 'if not description_error', "
        "return bị bọc trong nhánh chết như 'if False:', hoặc chốt bị dời vào hàm con "
        'không ai gọi)',
        bool(guards),
    )
    mkdir_lines = [
        node.lineno
        for node in ast.walk(save_skill)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'mkdir'
    ]
    check('tìm thấy lời gọi mkdir trong save_skill (AST)', bool(mkdir_lines))
    if guards and mkdir_lines and assignments:
        first_guard = min(guard.lineno for guard in guards)
        check(
            'POST /skills chặn TRƯỚC mọi mkdir (request bị từ chối không để lại folder '
            'skill rỗng trên đĩa)',
            first_guard < min(mkdir_lines),
        )
        check(
            'chốt chặn nằm SAU lời gọi validate_description (rẽ nhánh trên biến đã gán)',
            min(node.lineno for node in assignments) < first_guard,
        )


main_tree = ast.parse(server_text('main.py'))
save_skill_node = next(
    (
        node
        for node in ast.walk(main_tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == 'save_skill'
    ),
    None,
)
check('tìm thấy hàm save_skill trong main.py (AST)', save_skill_node is not None)
if save_skill_node is not None:
    check_save_skill_guard(save_skill_node)

# ---- learn.py: the skill-writing standard goes into the prompt, the cap applies on promote ----
learn_source = server_text('learn.py')
check('learn.py nhúng chuẩn viết skill vào prompt', 'CHUẨN VIẾT SKILL' in learn_source)
check(
    'learn.py nội suy SKILL_DESC_MAX vào prompt (không hardcode số)',
    'SKILL_DESC_MAX' in learn_source,
)
check('learn.py ép trần description khi promote', 'validate_description' in learn_source)

# ---- learn.py: frontmatter of a learned skill must be YAML-safe (a real round trip) ----
# A behaviour test, not a substring scan: it calls the very function learn.py uses to build the
# frontmatter and reads the result back with split_frontmatter, so breaking learn.py turns it red
# with nobody needing to update the test.
#
# Why import learn instead of rebuilding the frontmatter string here: a rebuilt string tests a
# COPY, which stays green forever even if learn.py goes back to unquoted values, the bug being
# fixed. Only the real code gives the test teeth. Importing learn is cheap (about 1 s, it only
# creates an APIRouter, no FastAPI app), so there is no reason to avoid it.
#
# The bug guarded: Vietnamese descriptions with a COLON are everyday (2 of 5 system skills need
# quoting). Writing 'description: Khai thác tri thức: tổng hợp' unquoted makes PyYAML raise,
# split_frontmatter swallows it and returns {}, and the skill loses ALL its frontmatter (name,
# group, origin, status too), so it silently stops routing.
import learn  # noqa: E402

build_frontmatter = getattr(learn, '_skill_frontmatter', None)
check(
    'learn.py có hàm _skill_frontmatter dựng frontmatter (tách ra để test được hành vi '
    'thật thay vì dựng lại bản sao trong test)',
    callable(build_frontmatter),
)

# Every value below is controlled by the FORK (the model), so it is treated as hostile input.
# (label, name, description, group)
ROUND_TRIP_CASES = [
    (
        'dấu hai chấm (bug thật, 2/5 skill hệ thống dính)',
        'Khai thác tri thức',
        'Khai thác tri thức: tổng hợp, so sánh.',
        'AI',
    ),
    (
        'hai chấm trong CẢ name/group (không chỉ description)',
        'Bộ dựng: Naota',
        'Tạo năng lực cho Naota.',
        'Vận hành: nội bộ',
    ),
    ('ký tự # (YAML hiểu là chú thích)', 'Tạo ảnh', 'Tạo ảnh #minhhoa theo mô tả.', 'Nội dung'),
    (
        'gạch nối đầu dòng (YAML hiểu là list item)',
        'Chuyển HTML',
        '- Chuyển HTML sang file Webcake .pke.',
        'Nội dung',
    ),
    ('nháy kép lồng trong giá trị', 'Skill "đặc biệt"', 'Gọi "cái này" rồi \'cái kia\'.', 'Chung'),
    ('xuống dòng giữa description', 'Nhiều dòng', 'Dòng một\nDòng hai', 'Chung'),
    (
        'tiếng Việt có dấu phải NGUYÊN VẸN (không bị \\uXXXX)',
        'Chuyển HTML',
        'Chuyển HTML sang file Webcake .pke.',
        'Nội dung',
    ),
]


def read_back(frontmatter, body):
    meta, _ = skill_router.split_frontmatter(frontmatter + body)
    return meta


def exact_string(meta, field, expected):
    # A dict means YAML read a mapping; "" means split_frontmatter swallowed a parse error.
    return isinstance(meta.get(field), str) and meta.get(field) == expected


if callable(build_frontmatter):
    for label, name, description, group in ROUND_TRIP_CASES:
        meta = read_back(build_frontmatter(name, description, group, LEARNED_DATE), 'thân skill\n')
        check(f'round-trip description - {label}', exact_string(meta, 'description', description))
        check(f'round-trip name - {label}', exact_string(meta, 'name', name))
        check(f'round-trip group - {label}', exact_string(meta, 'group', group))
    # Our own fields (not model-controlled) must survive the quoting too.
    sample = build_frontmatter('Tên', 'Mô tả: có hai chấm.', 'AI', LEARNED_DATE)
    meta = read_back(sample, 'thân\n')
    check('frontmatter giữ origin: naota-learned', meta.get('origin') == 'naota-learned')
    check('frontmatter giữ status: active', meta.get('status') == 'active')
    check('frontmatter có created', bool(meta.get('created')))
    # Field order stays name, description, group, origin, status, created, so a diff against
    # earlier learned skills stays readable.
    field_order = [line.split(':', 1)[0] for line in sample.strip().split('\n')[1:-1]]
    check(
        'thứ tự trường frontmatter giữ nguyên name/description/group/origin/status/created',
        field_order == FRONTMATTER_ORDER,
    )

    # CANARY: proves the round trips above mean something. The OLD unquoted form must break; if
    # it ever reads cleanly, those checks prove nothing any more and we want to know at once.
    unquoted_frontmatter = (
        '---\nname: Khai thác tri thức\n'
        'description: Khai thác tri thức: tổng hợp, so sánh.\n'
        'group: AI\norigin: naota-learned\nstatus: active\ncreated: 2026-07-17\n---\n'
    )
    old_meta = read_back(unquoted_frontmatter, 'thân\n')
    check(
        'CANARY: dạng CŨ (không bọc nháy) thật sự làm vỡ frontmatter -> check round-trip '
        'ở trên có quyền lực thật, không phải luôn-xanh',
        not isinstance(old_meta.get('description'), str),
    )

if _fails:
    print(f'\nFAIL - test_skill_caps: {len(_fails)} lỗi: {_fails}')
    sys.exit(1)
print('\nOK - test_skill_caps: tất cả pass')
