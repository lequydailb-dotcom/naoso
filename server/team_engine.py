"""The engine for one team chat turn: the INTERACTIVE CHAT and HAND-OFF contract, kept apart from
the Resonance contract.

Team turns used to build their engine with `main._resonance_engine`, which is the Resonance
contract: the BACKGROUND model, accepting only the two text-only mechanisms that were verified
(the `can_use_tool` gate for Claude, `no_tools` for API engines). On a machine whose background
model was Codex (ChatGPT plan), `resonance.pick_text_only_link` refused before any model call, the
runner counted that as an engine build failure, and the caller dropped the failed result. The team
went silent without a single line of explanation.

The contract here:
- Model: the assistant's own (`model` + `model_provider` in its agent file). With none set, or a
  provider that cannot run yet (missing key, CLI not installed), the turn uses the MAIN model from
  the Models page. Never the background model, never a third provider, no fallback chain: when the
  chosen provider cannot run text only, the turn shows the reason in the chat and the owner changes
  the assistant's model or presses Retry.
- Permissions: the team turn's existing limits stay (ruling R3): text only, an empty folder, no MCP,
  no hub. Any tool event that leaks out still fails the turn (`team_runner.TextOnlyOutcome`); no
  escalation, no Auto. The exception is the Work and Help turns of a team job
  (`team_runner.TOOL_ROLES`), which run WITH tools like a private chat (`build_tools`). Chat,
  planning, summary, sweep and learning turns stay text only.

How each provider is kept text only:
- `anthropic-cli`: the caller's sandboxed Claude engine (`allowed_tools` matching no tool, no MCP).
- `openai-oauth` (Codex): no `-p` profile (that is where the hub lives), `mcp_servers={}`, the
  native tools turned off with `features.*` flags, and ALWAYS `--sandbox read-only`, even when the
  machine sets `NAOTA_CODEX_SANDBOX=off`. A text-only turn runs no command, so a broken sandbox in
  Docker does not spoil the answer, and the tool that remains (`apply_patch`) is refused by Codex's
  policy layer ("writing is blocked by read-only sandbox"). Verified with Codex 0.153.4 against a
  fake Responses server: the tool list sent to the model held only `request_user_input` and
  `apply_patch`, and an `apply_patch` writing outside the folder was refused.
- API engines: `no_tools` (the hub is never asked, the model is offered no tool).
- Grok Build and Antigravity: no verified text-only mechanism yet (Grok keeps native read tools,
  `agy` reads MCP from the machine's shared file). The turn reports a clear error instead of
  running on some other provider."""

from __future__ import annotations

from typing import Any, Callable, Optional

import aux_engine

# The Codex text-only recipe lives in claude_cli and is shared by team turns,
# `aux_engine.strip_tools` and a goal's Auto turns. These two names stay for older callers.
from claude_cli import CODEX_TEXT_ONLY_OFF_FEATURES as CODEX_OFF_FEATURES  # noqa: F401
from claude_cli import codex_text_only

CLAUDE = aux_engine.CLAUDE
CODEX = aux_engine.CODEX

_NOT_READY = 'provider chưa sẵn sàng'


class TeamEngineUnavailable(RuntimeError):
    """No text-only engine can be built for the chosen provider; `reason` is for the owner."""

    def __init__(self, reason: str, provider: str = ''):
        super().__init__(reason)
        self.reason, self.provider = reason, provider


def _provider_of(spec) -> str:
    return str(spec.get('provider') or CLAUDE)


def _model_of(spec) -> str:
    return str(spec.get('model') or '')


def _is_api(provider) -> bool:
    return provider in aux_engine.API_PROVIDERS


def text_only_supported(provider: str) -> bool:
    """Claude (gate), Codex (flags plus read-only sandbox) and API engines run text only."""
    name = str(provider or '')
    return name in {CLAUDE, CODEX} or _is_api(name)


def tools_supported(provider: str) -> bool:
    """Every provider with a background builder can run a Work/Help turn WITH tools."""
    name = str(provider or '')
    with_builder = {CLAUDE, CODEX, aux_engine.GROK_CLI, aux_engine.ANTIGRAVITY}
    return name in with_builder or _is_api(name)


def choose_spec(
    agent_model: str,
    agent_provider: str,
    main: dict,
    resolve: Callable[[str, str], str],
    available: Callable[[dict], tuple],
    tools: bool = False,
) -> dict:
    """The {provider, model, source, note} a team turn of one assistant runs on."""
    # `resolve(model, provider)` is the agent provider rule (main._agent_model_provider) and
    # `available(spec)` returns (ok, reason). When the assistant's own model cannot run, the main
    # model is used and `note` says why (shown on the message). `tools=True` asks for a Work/Help
    # turn with tools, where Grok Build and Antigravity also qualify.
    note = ''
    own = str(agent_model or '').strip()
    if own:
        provider = resolve(own, str(agent_provider or ''))
        candidate = {'provider': provider, 'model': own, 'source': 'agent', 'note': ''}
        fits = tools_supported if tools else text_only_supported
        if fits(provider):
            usable, reason = available(candidate)
        else:
            # Grok Build, Antigravity: no verified text-only mechanism. Run on the main model and
            # SAY so on the message, rather than silently switching or failing every message.
            usable = False
            reason = 'chưa chạy được lượt nhóm chỉ chữ (còn công cụ native không tắt riêng được)'
        if usable:
            return candidate
        why = str(reason or '').strip().rstrip('.')
        note = (
            f'Model riêng của trợ lý ({provider}) chưa dùng được: {why}. '
            'Lượt này chạy bằng model chính.'
        )
    fallback = dict(main or {})
    return {
        'provider': str(fallback.get('provider') or CLAUDE),
        'model': str(fallback.get('model') or ''),
        'source': 'main',
        'note': note,
    }


def _require_ready(provider: str, model: str, settings) -> None:
    ready, reason = aux_engine.availability({'provider': provider, 'model': model}, settings)
    if not ready:
        raise TeamEngineUnavailable(str(reason or _NOT_READY), provider)


def build(spec: dict, base: Any, tag: str, settings: Optional[dict] = None) -> Any:
    """A text-only engine for `spec`, or TeamEngineUnavailable when none can be built."""
    # `base` is the sandboxed Claude engine (empty folder, no MCP, a gate refusing every tool) the
    # caller built with the assistant's system prompt.
    provider, model = _provider_of(spec), _model_of(spec)
    if provider == CLAUDE:
        if not getattr(base, 'allowed_tools', None):
            raise TeamEngineUnavailable('engine Claude không có cổng chặn công cụ', provider)
        base.model = model or None
        return base
    _require_ready(provider, model, settings)
    prompt = getattr(base, 'system_prompt', None)
    if provider == CODEX:
        from claude_cli import CodexCLI

        cli = CodexCLI(
            cwd=getattr(base, 'cwd', None), tag=tag, model=model or None, instructions=prompt
        )
        return codex_text_only(cli)
    if _is_api(provider):
        engine = aux_engine._ApiAuxEngine(
            provider=provider,
            model=model,
            system_prompt=prompt,
            vault_root=None,
            mode='suggest',
            tag=tag,
        )
        engine.no_tools = True
        return engine
    message = (
        f'{provider} chưa chạy được lượt nhóm chỉ chữ (còn công cụ native không tắt riêng cho '
        'lượt này được). Đổi model của trợ lý ở trang Cộng sự sang Claude, ChatGPT (Codex) hay '
        'một model API'
    )
    raise TeamEngineUnavailable(message, provider)


def build_tools(
    spec: dict,
    base: Any,
    tag: str,
    settings: Optional[dict] = None,
    mode: str = 'full',
    codex_profile: Optional[Callable[[], Any]] = None,
) -> Any:
    """An engine WITH tools for the Work/Help turn of a team job."""
    # `base` is the Claude engine the caller built as for a private chat: cwd is the team's work
    # folder (or the brain), the MCP hub is attached at level `mode`, `naota_vault` is the brain.
    # Other providers go through the background builders (`aux_engine._build_*`), so permissions
    # follow one path: the hub gates by level, as do Codex's sandbox and Grok's deny flags. Like a
    # full background job there is no fallback chain: a provider that cannot run says so clearly.
    provider, model = _provider_of(spec), _model_of(spec)
    if provider == CLAUDE:
        base.model = model or None
        return base
    _require_ready(provider, model, settings)
    target = {'provider': provider, 'model': model}
    if provider == CODEX:
        return aux_engine._build_codex(target, base, mode, tag, codex_profile)
    builders = {
        aux_engine.GROK_CLI: aux_engine._build_grok,
        aux_engine.ANTIGRAVITY: aux_engine._build_antigravity,
    }
    builder = builders.get(provider) or (aux_engine._build_api if _is_api(provider) else None)
    if builder is None:
        raise TeamEngineUnavailable(f'{provider} chưa dựng được lượt làm việc có công cụ', provider)
    return builder(target, base, mode, tag)
