"""Export of a whole team as one file: no secrets, no model picks, no Auto switches inside.

python tests/run.py team_bundle
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import io
import json
import tempfile
import zipfile
from pathlib import Path

import share_bundle  # noqa: E402
import team_bundle as tb  # noqa: E402

failed = []


def check(name, cond):
    print(f"{'ok   ' if cond else 'FAIL '}{name}")
    if not cond:
        failed.append(name)


def write_tree(root, files):
    """Create every relative path in `files` under `root` with the given text."""
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')


def brain_dirs(root):
    return {
        'agents_dir': root / 'agents',
        'workflows_dir': root / 'workflows',
        'skills_root': root / 'skills',
    }


# A source brain whose agents and skill are sprinkled with secrets the export must scrub.
source = Path(tempfile.mkdtemp(prefix='naota-teamsrc-'))
(source / 'workflows').mkdir()
write_tree(
    source,
    {
        'agents/lan.md': (
            '---\nname: Lan\nrole: Marketing\nmodel: claude-opus\nmodel_provider: anthropic-cli\n'
            'auto: true\nskills:\n- viet-email\ntags:\n- Marketing\n---\n'
            'Dùng key sk-ant-api03-ABCDEFGHIJKLMNOP để gọi. password: hunter2hunter2\n'
        ),
        'agents/minh.md': (
            '---\nname: Minh\n---\nBot token 123456789:AAEhBP0av28zVhzTFr7XZ_abcdefghijklmn\n'
        ),
        'skills/viet-email/SKILL.md': '---\nname: viet-email\n---\nghp_abcdefghijklmnop1234\n',
    },
)

plain_bundle, _ = share_bundle.build_bundle('agent', ['lan', 'minh'], **brain_dirs(source))
team_info = {
    'name': 'Team Marketing',
    'description': 'Chạy quảng cáo, token=abcdefghijklmnop',
    'tags': ['Marketing'],
}
rules = ['Luôn trả lời ngắn', 'Key của shop là AIzaSyA1234567890abcdefghijklmnopqrstuv']
team_manifest = tb.team_manifest(team_info, ['lan', 'minh'], 'lan', rules)
team_file = tb.add_team_entry(plain_bundle, team_manifest)
archive = zipfile.ZipFile(io.BytesIO(team_file))


def entry_text(name):
    return archive.read(name).decode('utf-8')


lan_text = entry_text('agents/lan.md')
check('team entry present', tb.TEAM_ENTRY in archive.namelist())
check('model fields dropped', 'model:' not in lan_text and 'model_provider' not in lan_text)
check('Auto switch dropped', 'auto:' not in lan_text)
check(
    'role, skills and tags kept',
    'role: Marketing' in lan_text and 'viet-email' in lan_text and 'Marketing' in lan_text,
)
check('API key scrubbed', 'sk-ant-api03' not in lan_text and '[REDACTED_KEY]' in lan_text)
check('password scrubbed', 'hunter2' not in lan_text)
check('bot token scrubbed', 'AAEhBP0av28' not in entry_text('agents/minh.md'))
check(
    'skill secret scrubbed', 'ghp_abcdefghijklmnop' not in entry_text('skills/viet-email/SKILL.md')
)

read_back = tb.read_team_entry(team_file)
check(
    'manifest read back',
    read_back
    and read_back['name'] == 'Team Marketing'
    and read_back['members'] == ['lan', 'minh']
    and read_back['leader'] == 'lan',
)
check('instruction secret scrubbed', 'AIzaSy' not in json.dumps(read_back))
check('description query secret scrubbed', 'abcdefghijklmnop' not in read_back['description'])
summary = tb.preview(team_file)
check(
    'preview lists members and skills',
    summary['ok'] and summary['members'] == ['lan', 'minh'] and summary['skills'] == ['viet-email'],
)
check(
    'plain bundle is not a team',
    tb.read_team_entry(plain_bundle) is None and not tb.preview(plain_bundle)['ok'],
)
check('garbage is not a team', tb.read_team_entry(b'not a zip') is None)

# An older Naota reads the same file as an ordinary bundle and just skips the team entry.
target = Path(tempfile.mkdtemp(prefix='naota-teamdst-'))
write_tree(target, {'agents/minh.md': '---\nname: Minh (mine)\n---\n'})
imported = share_bundle.import_bundle(team_file, 'team.naota.zip', **brain_dirs(target))
kept_minh = (target / 'agents' / 'minh.md').read_text(encoding='utf-8')
check(
    'partners imported, existing one kept',
    'agent:lan' in imported['imported']
    and 'agent:minh' in imported['skipped']
    and 'Minh (mine)' in kept_minh,
)
check(
    'no stray file from the team entry',
    not (target / tb.TEAM_ENTRY).exists() and not imported['errors'],
)
present, absent = tb.resolve_members(read_back, imported['imported'], imported['skipped'], {'minh'})
check('members resolved to what is present', present == ['lan', 'minh'] and absent == [])
present, absent = tb.resolve_members(read_back, [], [], set())
check('missing members reported', present == [] and absent == ['lan', 'minh'])

print()
print('FAIL' if failed else 'PASS', f'({len(failed)} failed)')
raise SystemExit(1 if failed else 0)
