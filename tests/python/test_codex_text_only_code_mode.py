"""A Codex team turn made text-only loses code mode completely, not just its host.

With Codex 0.171, turning off `features.code_mode_host` alone left the run-code tool available.
The model called it, got "code-mode host is disabled" back, and told the team it "could not
read the config". The text-only variant therefore switches every code mode flag off."""

import _paths  # noqa: F401
import team_engine

CODE_MODE_FEATURES = ('code_mode', 'code_mode_only', 'code_mode_host')
# What the team turn had before: code mode on and a model pinned.
TEAM_TURN_CONFIG = ('features.code_mode=true', 'model="gpt-6-astra"')


class CodexTurnStub:
    """Only the fields codex_text_only() looks at and changes."""

    profile = 'naota'
    hub_turn = True
    sandbox = 'workspace-write'

    def __init__(self):
        self.extra_config = list(TEAM_TURN_CONFIG)


restricted = team_engine.codex_text_only(CodexTurnStub())
config = restricted.extra_config

for feature in CODE_MODE_FEATURES:
    assert f'features.{feature}=false' in config, (feature, config)
assert 'features.code_mode=true' not in config, config
assert restricted.profile is None and not restricted.hub_turn and restricted.sandbox == 'read-only'
print('ALL PASS')
