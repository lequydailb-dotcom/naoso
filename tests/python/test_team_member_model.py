"""Each member card on the Team tab names the model that member runs on (owner, 18/11/2026).

    python tests/run.py team_member_model -v

Asked for by the owner: "trong team nhìn được model của các thành viên, như vậy sẽ dễ kiểm soát
hơn". The team meta holds the model a team turn would try first (the assistant's own model, or
the main model when it has none); member_views hands it through only while the assistant file
is still confirmed to belong to that member. A real TeamStore on throwaway SQLite, a fake
registry, and no model call.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import tempfile
from pathlib import Path

import team_api  # noqa: E402
import team_store  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


class FakeRegistry:
    """Only the lookup member_views needs: agent key -> registry row."""

    def __init__(self, rows):
        self.rows = rows

    def agents_by_keys(self, root, keys):
        return {key: self.rows.get(key) for key in keys}


def meta_row(slug, provider, model, label, main):
    return {
        'slug': slug,
        'name': slug.title(),
        'provider': provider,
        'avatar': None,
        'title': '',
        'model': model,
        'model_label': label,
        'model_main': main,
    }


AGENTS_META = [
    meta_row('an', 'anthropic-cli', 'claude-opus-5-5', 'Claude Code', False),
    meta_row('duy', 'openai-oauth', 'gpt-5.5', 'ChatGPT', True),
    meta_row('mai', 'anthropic-cli', 'claude-sonnet-5-5', 'Claude Code', False),
]
# Mai's file is no longer confirmed, so the card must not borrow whatever model sits there now.
REGISTRY_STATUS = {
    'k_an': ('an', 'active'),
    'k_duy': ('duy', 'active'),
    'k_mai': ('mai', 'missing'),
}

work_dir = Path(tempfile.mkdtemp(prefix='naota-team-model-'))
brain_root = str(work_dir)
registry = FakeRegistry(
    {key: {'slug': slug, 'status': status} for key, (slug, status) in REGISTRY_STATUS.items()}
)
api = team_api.TeamApi(
    team_api.TeamApiDeps(
        brain_key=lambda b: brain_root,
        session_store=lambda: None,
        task_store=lambda: None,
        resonance_store=lambda: registry,
        agents_meta=lambda r: AGENTS_META,
        agent_info=lambda r, k: None,
        engine_for=lambda *a: None,
    )
)
api._teams = team_store.TeamStore(work_dir / 'team.sqlite3')
team_id = team_store.new_team_id()
api._teams.create_team(brain_root, 'Blog', '', 'sess-1', team_id=team_id)
for key, (slug, _) in REGISTRY_STATUS.items():
    api._teams.add_member(team_id, key, slug)

card_of = {view['agent_key']: view for view in api.member_views(api._teams.get(team_id))}
check(
    'an assistant with its own model: engine, model, not the main one',
    card_of['k_an']['model'] == {'model': 'claude-opus-5-5', 'label': 'Claude Code', 'main': False},
    card_of['k_an'],
)
check(
    'an assistant without a model of its own follows the main model, and says so',
    card_of['k_duy']['model'] == {'model': 'gpt-5.5', 'label': 'ChatGPT', 'main': True},
    card_of['k_duy'],
)
check(
    "a member whose file is not confirmed as it shows no model (it could be another assistant's)",
    card_of['k_mai']['model'] is None,
    card_of['k_mai'],
)

# Where main.py builds that meta.
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
meta_builder = main_source.split('def _resonance_agents_meta(root):', 1)[1].split('\ndef ', 1)[0]
check(
    "the team meta gives the model a team turn picks first: the assistant's own, else the main model",
    '"model": own_model or fallback_model' in meta_builder
    and '"model_main": not own_model' in meta_builder
    and 'fallback_model = str(_effective_main({"model": model_cfg}).get("model") or "")'
    in meta_builder
    and '"model_label": str((_provider_def(provider) or {}).get("label") or provider)'
    in meta_builder,
    meta_builder[:600],
)

if failures:
    raise SystemExit(f'\nFAILED {len(failures)}')
print('\nALL OK')
