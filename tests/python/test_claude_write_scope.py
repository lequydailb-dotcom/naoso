"""Below Full access, Claude Code's built-in Write and Edit may only touch the brain (security
fix of 2026-11-10).

    python tests/run.py claude_write_scope

Loops, reminders and Kanban jobs at the "auto" level start Claude Code with an allow-list of
tool NAMES such as Read, Write and Edit. Write and Edit accept any path, and the hub only guards
protected paths for its own file tool, so a job steered by text it had read could create a
Full-access loop or a plugin. claude_write_scope_hook.py adds the hook that stops this.
"""

from _paths import ROOT
import asyncio
import os
import sys
import tempfile
from pathlib import Path

scratch = Path(tempfile.mkdtemp(prefix='naota-wscope-')).resolve()
state_dir = scratch / 'state'
os.environ['NAOTA_STATE_DIR'] = str(state_dir)
state_dir.mkdir()
BRAIN = scratch / 'brain'
(BRAIN / 'drafts').mkdir(parents=True)
(BRAIN / 'plugins').mkdir()
OTHER_BRAIN = scratch / 'other-brain'
OTHER_BRAIN.mkdir()

import claude_write_scope_hook as write_scope  # noqa: E402
import team_gate  # noqa: E402

failures = []


def check(name, cond, extra=None):
    detail = '' if cond or extra is None else f'  [{extra}]'
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


class FakeEngine:
    """Only the attributes the write-scope hook reads off a Claude engine."""

    def __init__(self, allowed=None, mode=None, vault=str(BRAIN), cwd=str(BRAIN), gate=''):
        self.allowed_tools = allowed
        self.naota_mode = mode
        self.naota_vault = vault
        self.cwd = cwd
        self.team_gate = gate
        self.tag = 'loop:x'
        self.trial_profile = None


LIMITED_TOOLS = ['Read', 'Write', 'Edit', 'Glob', 'Grep', 'LS', 'mcp__naota']

PROTECTED_TARGETS = (
    'plugins/x/plugin.py',
    'plugins/x/plugin.yaml',
    'Naota/loops/x.md',
    'Naota/reminders.json',
    '.claude/settings.json',
    '.git/config',
    '.grok/config.toml',
    'CLAUDE.md',
    'sub/.git/hooks/pre-commit',
    'Plugins/x/plugin.py',
    'naota/loops/x.md',
    'claude.md',
    '.GIT/config',
    'plugins./x.py',
)


def is_restricted(**engine_fields):
    return write_scope.restricted(FakeEngine(**engine_fields))


def check_which_runs_are_restricted():
    check(
        'auto job with a whitelist is restricted', is_restricted(allowed=LIMITED_TOOLS, mode='auto')
    )
    check(
        'suggest job with a whitelist is restricted',
        is_restricted(allowed=LIMITED_TOOLS, mode='suggest'),
    )
    check('a whitelist with no level attached is restricted', is_restricted(allowed=LIMITED_TOOLS))
    check("the owner's chat (no whitelist) is not", not is_restricted(mode='full'))
    check(
        'a Full-access job is not',
        not is_restricted(mode='full') and not is_restricted(allowed=LIMITED_TOOLS, mode='full'),
    )
    check(
        'a gated Team step keeps its own hook',
        not is_restricted(allowed=LIMITED_TOOLS, mode='auto', gate='g1'),
    )


def check_what_may_be_written():
    scope = write_scope.roots_of(FakeEngine(LIMITED_TOOLS, 'auto'))

    def reason(tool, tool_input, base=str(BRAIN)):
        return write_scope.refusal_for(tool, tool_input, scope, base)

    def allowed(tool, path):
        return reason(tool, {'file_path': path}) == ''

    check(
        'an ordinary file in the brain (absolute path)',
        allowed('Write', str(BRAIN / 'drafts' / 'a.md')),
    )
    check('an ordinary file in the brain (relative path)', allowed('Edit', 'drafts/a.md'))
    check('a new folder in the brain', allowed('Write', '06 - Sources/moi/x.md'))
    for target in PROTECTED_TARGETS:
        check(f'refused: {target}', not allowed('Write', target))
    check('refused: a file outside the brain', not allowed('Write', str(OTHER_BRAIN / 'a.md')))
    check(
        'refused: the state directory',
        not allowed('Write', str(state_dir / 'plugins' / 'x' / 'plugin.py')),
    )
    check('refused: climbing out with ..', not allowed('Write', 'drafts/../../other-brain/a.md'))
    check('refused: /etc', not allowed('Edit', '/etc/cron.d/x'))
    check(
        'NotebookEdit is judged by notebook_path',
        reason('NotebookEdit', {'notebook_path': '/etc/x.ipynb'}) != '',
    )
    try:
        os.symlink(str(OTHER_BRAIN), str(BRAIN / 'lien-ket'))
        check(
            'refused: a symlink in the brain that leads outside',
            not allowed('Write', 'lien-ket/a.md'),
        )
    except OSError:
        pass
    # These two calls leave the base folder out on purpose: the hook must cope without it.
    check(
        'read tools are never judged here',
        write_scope.refusal_for('Read', {'file_path': '/etc/passwd'}, scope) == '',
    )
    check(
        'the refusal says it is a permission rule, not a disk error',
        'rào bảo mật' in write_scope.refusal_for('Write', {'file_path': '/etc/x'}, scope),
    )


def check_work_folder_beside_the_brain():
    # A job working in a repo next to the brain may write in that repo, and nowhere else new.
    repo = scratch / 'repo'
    repo.mkdir()
    scope = write_scope.roots_of(FakeEngine(LIMITED_TOOLS, 'auto', cwd=str(repo)))

    def reason(path):
        return write_scope.refusal_for('Write', {'file_path': path}, scope, str(repo))

    check(
        'the folder the run works in is in scope too',
        reason('src/a.py') == '' and reason(str(BRAIN / 'drafts/b.md')) == '',
    )


def check_protected_rel_ignores_case():
    guarded = team_gate.protected_rel
    check(
        'protected_rel: exact spellings as before',
        guarded('plugins/a.py')
        and guarded('Naota/loops/a.md')
        and guarded('x/CLAUDE.md')
        and not guarded('drafts/a.md')
        and not guarded('notes/plugins.md'),
    )
    check(
        'protected_rel: other spellings of the same folders',
        guarded('Plugins/a.py')
        and guarded('NAOTA/loops/a.md')
        and guarded('x/claude.md')
        and guarded('.Claude/settings.json'),
    )


def check_hook_answers():
    hook = write_scope.make_hook(FakeEngine(LIMITED_TOOLS, 'auto'))

    def ask(tool, tool_input):
        return asyncio.run(hook({'tool_name': tool, 'tool_input': tool_input}, 't', None))

    denied = ask('Write', {'file_path': 'plugins/x/plugin.py'})
    check(
        'hook denies a protected write',
        denied.get('hookSpecificOutput', {}).get('permissionDecision') == 'deny',
        denied,
    )
    check('hook lets an ordinary write through', ask('Write', {'file_path': 'drafts/a.md'}) == {})
    check('hook ignores other tools', ask('Bash', {'command': 'ls'}) == {})


def check_hook_on_the_engine():
    import claude_sdk_engine
    import claude_secret_hook

    sdk = claude_sdk_engine.ClaudeSDK
    if not sdk.pre_tool_hooks_supported():
        print('skip  SDK without PreToolUse hooks')
        return
    check('install wraps ClaudeSDK._options', write_scope.install())
    claude_secret_hook.install()
    check(
        'the secret hook stays the outermost wrapper',
        getattr(sdk._options, '_naota_secret_hook', False),
    )
    outermost = sdk._options
    write_scope.install()
    claude_secret_hook.install()
    check('installing again does not stack wrappers', sdk._options is outermost)

    def pre_tool_hooks(allowed, mode):
        engine = sdk(system_prompt='x', cwd=str(BRAIN), tag='loop:t', allowed_tools=allowed)
        engine.naota_mode = mode
        engine.naota_vault = str(BRAIN)
        matchers = (getattr(engine._options(), 'hooks', None) or {}).get('PreToolUse') or []
        return [hook for matcher in matchers for hook in (matcher.hooks or [])]

    def has_write_scope(hooks):
        return any(getattr(hook, '_naota_write_scope_hook', False) for hook in hooks)

    check(
        'an auto job carries the write-scope hook',
        has_write_scope(pre_tool_hooks(LIMITED_TOOLS, 'auto')),
    )
    check(
        'and still the secret hook',
        claude_secret_hook.secret_guard_hook in pre_tool_hooks(LIMITED_TOOLS, 'auto'),
    )
    check("the owner's chat does not", not has_write_scope(pre_tool_hooks(None, 'full')))


def check_install_order_in_claude_cli():
    source = (ROOT / 'server' / 'claude_cli.py').read_text(encoding='utf-8')
    write_scope_at = source.find('claude_write_scope_hook.install()')
    secret_at = source.find('claude_secret_hook.install()')
    check(
        'claude_cli installs it where it builds every Claude engine, before the secret hook',
        0 < write_scope_at < secret_at,
    )


check_which_runs_are_restricted()
check_what_may_be_written()
check_work_folder_beside_the_brain()
check_protected_rel_ignores_case()
check_hook_answers()
check_hook_on_the_engine()
check_install_order_in_claude_cli()

if failures:
    print(f'\nFAIL - {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_claude_write_scope')
