"""Test: shrink the FIXED HEAD that every chat turn pays for.

    python tests/run.py prefix_slim

Background (measured on a real brain): the per-turn prefix grew from 38k to 85k
tokens. Broken down: Claude Code itself ~49k, Naota's system prompt 14.4k, hub
tools 8k, the brain's skill list ~5k, the brain's CLAUDE.md 5.3k. MEMORY.md was
only 5.7k, about 7%, so memory is NOT cut (tried: trimming descriptions to 60
characters saved just 1.4k tokens, a bad trade for that much recall).

The real culprit was skills: the brain went from 7 skills to 30 and the prefix
rose in step. 14 of the 30 broke the project's OWN 150-character limit, the
longest at 1,018.

What this test covers:
1. The `.claude/skills` mirror (what Claude Code reads natively) trims descriptions to <= 150 while the
   canonical copy keeps the user's words. Nothing is lost: the description only routes, the router has
   always cut at 150, and the skill body still loads in full when called.
2. The memory index has a CEILING and degrades step by step: shorten descriptions first, dropping lines
   is the LAST step.
3. CLAUDE.md no longer carries long file templates (moved into the naota-builder skill) but KEEPS every
   safety and behaviour rule."""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import re
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-prefix-')

import yaml  # noqa: E402

import system_sync as ss  # noqa: E402
import skill_router  # noqa: E402

failures = []


def expect(label, passed):
    print(('  OK   ' if passed else '  FAIL ') + label)
    if not passed:
        failures.append(label)


FRONTMATTER = re.compile(r'^---\n(.*?)\n---\n', re.S)


def frontmatter_of(text):
    match = FRONTMATTER.match(text)
    return (yaml.safe_load(match.group(1)) if match else {}) or {}


def description_of(text):
    return frontmatter_of(text).get('description') or ''


def body_of(text):
    match = FRONTMATTER.match(text)
    return text[match.end() :] if match else text


# The mirror's limit is the short summary length: Naota's own router reads the whole
# description (skill_finder), while Claude Code lists every mirrored skill with its
# description at the top of each session.
CAP = skill_router.SKILL_SUMMARY_MAX
expect('mirror cap comes from skill_router (one source of truth)', CAP == 150)
expect(
    'the mirror uses the short form, not the 1,024 write cap',
    'SKILL_SUMMARY_MAX' in (ROOT / 'server' / 'system_sync.py').read_text(encoding='utf-8'),
)

# ---- 1. Descriptions are trimmed in the mirror ----
LONG_TEXT = 'Kich hoat khi nguoi dung muon ' + ('lam viec gi do rat cu the va dai dong. ' * 30)
YAML_STYLES = {
    'tran': f'---\nname: A\ndescription: {"x" * 400}\ngroup: G\n---\nTHAN A',
    'nhay kep': f'---\nname: B\ndescription: "{LONG_TEXT}"\ngroup: G\n---\nTHAN B',
    'gap >-': '---\nname: C\ndescription: >-\n  '
    + ('dai ' * 120)
    + '\n  het.\ngroup: G\n---\nTHAN C',
    'khoi |': '---\nname: D\ndescription: |\n  ' + ('y' * 500) + '\ngroup: G\n---\nTHAN D',
}
for style, original in YAML_STYLES.items():
    trimmed = ss._cap_desc(original, CAP)
    expect(f"cat duoc kieu '{style}'", trimmed is not None)
    if not trimmed:
        continue
    expect(f"  '{style}': description <= {CAP}", len(description_of(trimmed)) <= CAP)
    expect(
        f"  '{style}': than skill NGUYEN VEN",
        body_of(trimmed).strip() == body_of(original).strip(),
    )
    expect(
        f"  '{style}': group con nguyen",
        description_of(trimmed) and frontmatter_of(trimmed).get('group') == 'G',
    )

expect(
    'mo ta ngan thi KHONG dung toi',
    ss._cap_desc('---\nname: E\ndescription: Ngan gon.\ngroup: G\n---\nT', CAP) is None,
)
expect('khong co frontmatter -> khong dung toi', ss._cap_desc('chi co than', CAP) is None)

# A real mirror run: canonical untouched, mirror trimmed, body identical.
brain_root = Path(tempfile.mkdtemp(prefix='naota-mirror-'))
skill_dir = brain_root / 'skills' / 'dai-dong'
skill_dir.mkdir(parents=True)
canonical_text = (
    f'---\nname: Dai dong\ndescription: {"z" * 900}\ngroup: Marketing\n---\n\n'
    '# Than skill\nnoi dung day du'
)
(skill_dir / 'SKILL.md').write_text(canonical_text, encoding='utf-8')
(skill_dir / 'references').mkdir()
(skill_dir / 'references' / 'them.md').write_text('phu luc', encoding='utf-8')
ss.mirror_skills(brain_root)
mirror_dir = brain_root / '.claude' / 'skills' / 'dai-dong'
mirror_file = mirror_dir / 'SKILL.md'
expect('mirror duoc tao', mirror_file.is_file())
mirror_text = mirror_file.read_text(encoding='utf-8')
expect(
    'canonical GIU NGUYEN chu cua nguoi dung',
    len(description_of((skill_dir / 'SKILL.md').read_text(encoding='utf-8'))) == 900,
)
expect('mirror bi cat ve <= tran', len(description_of(mirror_text)) <= CAP)
expect(
    'mirror giu nguyen than skill',
    body_of(mirror_text).strip() == body_of(canonical_text).strip(),
)
expect(
    'file khac trong package van duoc chep',
    (mirror_dir / 'references' / 'them.md').is_file(),
)

# ---- 2. A ceiling on the memory index ----
import main  # noqa: E402

INDEX_LINE = '- [Ky uc so {i}](facts/ky-uc-{i}.md) - ' + 'mo ta rat dai de test tran chi muc ' * 4
memory_index = '# Bộ nhớ - Index\n\n' + '\n'.join(INDEX_LINE.format(i=i) for i in range(60))


def count_items(index_text):
    return sum(1 for line in index_text.split('\n') if main._MEM_ITEM_RE.match(line))


fit = main._fit_memory_index
all_items = count_items(memory_index)
expect('dung 60 ky uc trong ban thu', all_items == 60)
expect('duoi tran -> giu NGUYEN VAN', fit(memory_index, len(memory_index) + 10) == memory_index)

for ceiling in (12000, 8000, 5000):
    fitted = fit(memory_index, ceiling)
    expect(f'tran {ceiling}: khong vuot qua nhieu', len(fitted) <= ceiling + 400)
    expect(
        f'tran {ceiling}: van giu DU {all_items} ky uc (chi rut mo ta)',
        count_items(fitted) == all_items,
    )

squeezed = fit(memory_index, 1200)
expect('tran cuc chat: buoc phai bo bot dong', count_items(squeezed) < all_items)
# The "read more" path MUST be lowercase `memory/`. These two lines once said `Memory/` with a
# capital, so the shortened index itself sent the model into a folder the app NEVER reads;
# writing there loses memories without a sound. See tests/python/test_memory_hoa_thuong.py.
expect(
    'bo dong thi PHAI noi ro con bao nhieu + duong doc tiep',
    'not listed here' in squeezed and 'memory/MEMORY.md' in squeezed,
)
expect('rut mo ta thi chi duong sang facts/', 'memory/facts/' in fit(memory_index, 8000))
# Hidden memories are listed BY NAME, so the model knows what is still there to read.
hidden = [i for i in range(60) if f'(facts/ky-uc-{i}.md)' not in squeezed]
expect(
    'bo dong thi van NEU TEN file cua ky uc bi an (it nhat ky uc dau tien bi an)',
    hidden and f'ky-uc-{hidden[0]}' in squeezed.split('not listed here')[-1],
)
expect(
    'bo dong: ten ky uc an kem duong doc memory/facts/<tên>.md',
    'memory/facts/<name>.md' in squeezed,
)
for ceiling in (1200, 4000):
    expect(
        f'bo dong: tran {ceiling} van giu duoi tran ke ca danh sach ten',
        len(fit(memory_index * 3, ceiling)) <= ceiling,
    )
expect(
    'CANARY: khong duong chi tiep nao quay lai cach viet Memory/ hoa',
    'Memory/' not in squeezed and 'Memory/' not in fit(memory_index, 8000),
)
expect(
    'tran doc duoc tu bien moi truong',
    'NAOTA_MEMORY_INDEX_MAX' in SERVER.joinpath('main.py').read_text(encoding='utf-8'),
)

# ---- 3. CLAUDE.md: templates gone, rules KEPT ----
claude_md = ROOT.joinpath('CLAUDE.md').read_text(encoding='utf-8')
expect(
    'da go mau frontmatter loop',
    'type: loop\nname: <Tên hiển thị tiếng Việt>' not in claude_md,
)
expect('da go mau plugin.py', 'def register(ctx):' not in claude_md)
expect('da go mau frontmatter agent/workflow', 'type: workflow\nname: <Tên>' not in claude_md)
expect('co tro toi naota-builder', 'naota-builder' in claude_md)

KEPT_RULES = (
    'mode: full',
    'enabled: false',
    'NAOTA_ENABLE_USER_PLUGINS',
    'AT MOST 1,024 characters',
    'NEVER leave `group` empty',
    'owner_chat',
    'notify: false',
    'em dash',
)
for rule in KEPT_RULES:
    expect(f'GIU luat: {rule}', rule in claude_md)

builder_skill = ROOT.joinpath('.claude/skills/naota-builder/SKILL.md').read_text(encoding='utf-8')
BUILDER_FIELDS = (
    'type: loop',
    'type: agent',
    'type: workflow',
    'plugin.yaml',
    'quiet_hours',
    'max_runs_per_day',
    'ambient_mcp',
    'tools_profile',
    'notify: false',
    'owner_chat',
)
for field in BUILDER_FIELDS:
    expect(f'naota-builder co phu: {field}', field in builder_skill)

print()
if failures:
    print(f'FAILED {len(failures)}: ' + '; '.join(failures))
    sys.exit(1)
print('PASS - tat ca')
