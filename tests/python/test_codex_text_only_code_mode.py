"""Turning a Codex team turn text-only must also take away code mode.

On Codex 0.171, switching off only `features.code_mode_host` still left the run-code tool in the
model's hands. It would call the tool, receive "code-mode host is disabled", and then tell the team
it "could not read the config". So the text-only variant disables code mode outright as well."""

from _paths import ROOT, SERVER  # noqa: F401
import team_engine


class CodexTurnStub:
    """The handful of attributes codex_text_only() reads and rewrites."""

    def __init__(self):
        self.profile = 'naota'
        self.hub_turn = True
        self.sandbox = 'workspace-write'
        self.extra_config = ['features.code_mode=true', 'model="gpt-6-astra"']


text_only = team_engine.codex_text_only(CodexTurnStub())
flags = text_only.extra_config

for feature in ('code_mode', 'code_mode_only', 'code_mode_host'):
    assert f'features.{feature}=false' in flags, (feature, flags)
assert 'features.code_mode=true' not in flags, flags
assert text_only.profile is None and not text_only.hub_turn and text_only.sandbox == 'read-only'
print('ALL PASS')
