"""Self-learning must never overwrite a memory fact that already exists.

What happened: a learning fork returned a fact whose `supersedes` named its own
slug. The append-only guard only left an existing file alone when `supersedes`
was empty, so that file (30 lines of deploy history and lessons learned) was
swapped for a one-paragraph summary and its `created` date reset to today.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import tempfile
from pathlib import Path

from learn import LearnDeps
from learn import LearnFeature

# Only memory facts are promoted in these tests.
MEMORY_ONLY_CAPS = {
    'memory': True,
    'wiki': False,
    'skill': False,
    'task': False,
    'agent': False,
    'workflow': False,
}

HISTORY_FACT = (
    '---\ntype: business\ncreated: 2026-10-01\nupdated: 2026-11-20\n---\n'
    'Odoo module cong trinh.\n\n## Lich su\n- v1 deploy\n- v2 deploy\n- bai hoc: backup truoc\n'
)
EM_DASH = '\u2014'
EN_DASH = '\u2013'


def _write_file(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def build_learner(tmp_path):
    deps = LearnDeps(
        build_system_prompt=lambda name: '',
        brain_root=lambda name: str(tmp_path),
        brain_memory_dir=lambda name: tmp_path / 'memory',
        resolve_subfolder=lambda root, key, default: str(tmp_path / 'Wiki'),
        aux_model=lambda: None,
        atomic_write_text=_write_file,
        sessions_store=None,
        state_dir=tmp_path,
        readonly_tools=['Read'],
    )
    return LearnFeature(deps)


def facts_dir(tmp_path):
    return tmp_path / 'memory' / 'facts'


def proposed_fact(**overrides):
    """A fact as the learning fork returns it; replaces nothing unless told to."""
    return {
        'slug': 'odoo-module',
        'title': 'Odoo module',
        'body': 'Short summary only.',
        'kind': 'business',
        'confidence': 3,
        'supersedes': '',
        **overrides,
    }


def promote(learner, *facts):
    return learner._promote_sync(
        'brain', {'facts': list(facts)}, learner.read_config(), MEMORY_ONLY_CAPS, allow_write=True
    )


def test_self_supersede_keeps_file(tmp_path):
    learner = build_learner(tmp_path)
    existing = facts_dir(tmp_path) / 'odoo-module.md'
    _write_file(existing, HISTORY_FACT)

    report = promote(learner, proposed_fact(supersedes='odoo-module'))

    assert (
        existing.read_text(encoding='utf-8') == HISTORY_FACT
    ), 'a fact that supersedes itself must not overwrite the file'
    assert 'odoo-module' not in report['facts']
    assert any('supersedes itself' in reason for reason in report['blocked']), report['blocked']


def test_existing_new_slug_with_other_supersedes_is_kept(tmp_path):
    # The slug already exists; pointing `supersedes` at some other file is no licence to overwrite.
    learner = build_learner(tmp_path)
    folder = facts_dir(tmp_path)
    _write_file(folder / 'odoo-module.md', HISTORY_FACT)
    _write_file(folder / 'old-thing.md', '---\ntype: business\n---\nOld.\n')

    promote(learner, proposed_fact(supersedes='old-thing'))
    assert (folder / 'odoo-module.md').read_text(encoding='utf-8') == HISTORY_FACT


def test_new_slug_superseding_old_still_works(tmp_path):
    # The legitimate path: a NEW slug replacing an old one. The old file is
    # marked, not erased, and dashes in the new body are cleaned up on write.
    learner = build_learner(tmp_path)
    folder = facts_dir(tmp_path)
    _write_file(folder / 'odoo-module.md', HISTORY_FACT)
    replacement = proposed_fact(
        slug='odoo-module-v3',
        body=f'New fact {EM_DASH} replaces the old one.',
        supersedes='odoo-module',
    )

    report = promote(learner, replacement)

    assert 'odoo-module-v3' in report['facts'], report
    new_text = (folder / 'odoo-module-v3.md').read_text(encoding='utf-8')
    assert EM_DASH not in new_text and EN_DASH not in new_text, new_text
    old_text = (folder / 'odoo-module.md').read_text(encoding='utf-8')
    assert 'superseded_by: odoo-module-v3' in old_text
    assert '- v2 deploy' in old_text, 'the old file keeps its history'


if __name__ == '__main__':
    for test in (
        test_self_supersede_keeps_file,
        test_existing_new_slug_with_other_supersedes_is_kept,
        test_new_slug_superseding_old_still_works,
    ):
        with tempfile.TemporaryDirectory() as scratch:
            test(Path(scratch))
    print('ok')
