"""The FULL permission level must really be full, on ALL FOUR background paths.

Run with: python tests/run.py full_quyen      (no network, no Claude CLI needed)

The real bug: a recurring reminder "at the set time read a Google Sheet, then post to the
Fanpage" got going and then stopped, reporting on Telegram:

    "Sheet Google cần đọc qua Google Drive, nhưng phiên chạy nhắc hẹn này bị chặn quyền, chỉ
     dùng được tool file nội bộ và mcp__naota, không gọi được Google Drive."

When the owner said "post it again" in a normal chat it posted at once. So the job WAS doable;
only the background session could not do it.

Root cause: Gmail / Google Drive / Google Calendar are wired into the Claude ACCOUNT, not into
Naota's MCP registry. They can only be reached through NATIVE `mcp__<name>__*` tools, which only
appear when the Claude session runs WITHOUT an allowlist (`allowed_tools=None`, so the SDK loads
`setting_sources`). Anything that quietly rebuilds a fence at full level kills that whole tool
group, and the model, which only sees "tool call failed", blames permissions and sends the owner
off fixing the wrong thing.

The four background paths do not share one engine builder (on purpose: their fences genuinely
differ), so the rule "full means ungated" has to be guarded on each path. That is this file's job.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

import aux_engine  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


def server_source(name):
    return (SERVER / name).read_text(encoding='utf-8')


# Part 1: Kanban jobs, the ONLY path that once forgot `execution_mode`.
from tasks import TasksFeature  # noqa: E402


class StubDeps:
    safe_tools = ['Read', 'Write', 'Glob']
    readonly_tools = ['Read', 'Glob']
    mcp_allow_patterns = staticmethod(lambda: ['mcp__naota'])


feature = object.__new__(TasksFeature)
feature.deps = StubDeps()


def lane(mode, capability='files'):
    """(allowed tools, mode, disallowed tools) a Kanban job would run with."""
    job = {'execution_mode': mode, 'capability': capability}
    return TasksFeature._lane_tools(feature, job)


allowed, passed_mode, disallowed = lane('full')
check('a full-level Kanban job has NO allowlist', allowed is None)
check('a full-level Kanban job blocks NO tool', disallowed == [])
check('and the mode reaches the hub spelled exactly', passed_mode == 'full')

# Full must be ungated for EVERY capability: "external-write" (posting, messaging) is the group
# that needs ambient connectors most, and the server only lets it run with mode=full.
for capability in ('files', 'code', 'research', 'mcp-read', 'external-write'):
    check(f"full + capability '{capability}' stays ungated", lane('full', capability)[0] is None)

# The three lower levels KEEP their fence. Loosening them would remove what they stand on.
for weaker_mode in ('auto', 'suggest', '', None, 'FULL_', 'toanquyen'):
    allowed, _, disallowed = lane(weaker_mode)
    check(
        f'level {weaker_mode!r} (not full) STILL has an allowlist',
        isinstance(allowed, list) and allowed,
    )
    check(f'level {weaker_mode!r} still blocks Task', 'Task' in disallowed)
auto_mcp_tools, _, _ = lane('auto', 'mcp-read')
check('the auto level can still call MCP through the hub', 'mcp__naota' in auto_mcp_tools)


# Part 2: the full level HAS a fallback chain, thanks to the stop-after-tool-call rule.
# Full used to get no chain, because dropping an engine midway could repost something already
# posted. Spec model-routing-spec 2.7 fixes exactly that: once an engine has called a tool and then
# fails, _FallbackChain STOPS instead of rerunning on another engine (test_aux_fallback guards that
# rule). A failure BEFORE the first tool call (out of quota at the start, signed out) has touched
# nothing outside, so switching is safe.
class StubClaudeCli:
    def __init__(self):
        self.model = None
        self.system_prompt = 'sys'
        self.naota_vault = '/tmp/brain'
        self.naota_mode = None
        self.tag = 'reminder'
        self.cwd = '/tmp/brain'


def model_settings(auxiliary, **keys):
    return {'model': {**keys, 'auxiliary': auxiliary}}


OPENROUTER_SETTINGS = model_settings(
    {'provider': 'anthropic-cli', 'model': ''}, openrouter_key='sk-or'
)

caller_cli = StubClaudeCli()
full_chain = aux_engine.swap(caller_cli, mode='full', tag='reminder', settings=OPENROUTER_SETTINGS)
check(
    "full has a fallback chain whose first engine is the caller's Claude (fence/allowlist kept)",
    isinstance(full_chain, aux_engine._FallbackChain) and full_chain._all()[0] is caller_cli,
)
check(
    'full: the API engines in the chain run at exactly full level in the hub',
    all(getattr(engine, 'naota_mode', 'full') == 'full' for engine in full_chain._all()[1:]),
)

auto_chain = aux_engine.swap(StubClaudeCli(), mode='auto', tag='loop', settings=OPENROUTER_SETTINGS)
check(
    'auto STILL gets a fallback chain (for light work, running beats not running)',
    isinstance(auto_chain, aux_engine._FallbackChain),
)

# When the owner picks an API provider for background work, the first engine is that provider.
API_SETTINGS = model_settings(
    {'provider': 'groq', 'model': 'llama'}, openrouter_key='sk-or', groq_api_key='sk-groq'
)
api_result = aux_engine.swap(StubClaudeCli(), mode='full', tag='reminder', settings=API_SETTINGS)
if isinstance(api_result, aux_engine._FallbackChain):
    leading_engine = api_result._all()[0]
else:
    leading_engine = api_result
check(
    'full + an owner-chosen API provider: the first engine uses that provider',
    getattr(leading_engine, 'provider', None) == 'groq',
)

# A provider without a key falls back to Claude instead of dying: old behaviour, kept at full.
KEYLESS_SETTINGS = model_settings({'provider': 'groq', 'model': 'llama'})
keyless_cli = StubClaudeCli()
check(
    'full + a provider without a key falls back to Claude, no crash',
    aux_engine.swap(keyless_cli, mode='full', settings=KEYLESS_SETTINGS) is keyless_cli,
)


# Part 3: API engines must SAY plainly that they lack native tools.
# Without that statement the model only sees "tool call failed" and invents a plausible but wrong
# reason. That is exactly what happened: it blamed permissions, the owner changed the level, and
# the level had never been wrong.
aux_source = server_source('aux_engine.py')
for required_phrase in ('Google Drive', 'mcp__<tên>__*', 'Bash', 'không có công cụ'):
    check(f'the API engine states {required_phrase!r}', required_phrase in aux_source)
check(
    'and it explicitly forbids blaming permissions',
    'không mô tả chuyện này là bị chặn quyền' in aux_source,
)


# Part 4: the other three background paths, as source canaries.
# Reminders and loops were already right; the canaries stop anyone from fencing them again the way
# tasks.py once was.
check(
    'a full-level reminder uses allowed_tools=None',
    "tools = None if level == 'full' else" in server_source('reminders.py')
    and 'tag=_engine_tag(),\n            allowed_tools=tools,' in server_source('reminders.py'),
)  # the tag is per reminder since then
check(
    'a full-level loop uses allowed_tools=None',
    "tag='loop', allowed_tools=None" in server_source('self_improve.py'),
)

# `strict` means "Naota's MCP only". At full it must be ignored, or the allowlist opens and the
# back door locks again: ambient connectors live OUTSIDE Naota's registry.
main_source = server_source('main.py')
apply_mcp_start = main_source.index('def _apply_mcp(')
apply_mcp = main_source[apply_mcp_start : apply_mcp_start + 2200]
check(
    'CANARY: the full level NEVER turns on strict-mcp-config',
    'cli.mcp_strict = (mode != "full"' in apply_mcp,
)

# Self-learning is READ-ONLY on purpose; that is not an oversight, so the canary keeps it so.
check(
    'self-learning stays read-only (deliberately, not loosened)',
    'allowed_tools=self.deps.readonly_tools' in server_source('learn.py'),
)

print()
if failed_checks:
    print(f'{len(failed_checks)} test HỎNG: ' + ', '.join(failed_checks))
    sys.exit(1)
print('Tất cả test full_quyen_ungated đã qua.')
