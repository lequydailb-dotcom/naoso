"""Which engine runs Naota's background work (loops, Kanban jobs, reminders, self-learning, ingest).

Background work used to be tied to Claude Code: the Models page could not move it to a ChatGPT plan
or a cheap API key to spare the Claude quota. This module is that switch.

How callers use it: they keep building the Claude engine exactly as before (allowlist, mode, MCP
file), then hand it to `swap()`. With Claude left as the background model `swap()` gives that same
object back. With another provider, `swap()` reads what the Claude engine already decided
(system prompt, cwd, vault, mode, allowlist) and builds the matching engine from it, so every safety
decision made upstream carries over instead of being worked out twice.

The engines differ in what TOOLS they get, which is the part to watch:
- anthropic-cli (Claude Code): native file tools, Bash and MCP, filtered per call by the allowlist.
- openai-oauth (Codex CLI): a real agent too (files plus MCP through the naota profile). It has no
  per-call allowlist, so the level maps onto its sandbox: suggest = read-only, auto =
  workspace-write, full = unrestricted.
- grok-cli (Grok Build on a SuperGrok / X Premium+ plan): a real agent with the hub wired through
  .grok/config.toml in the brain. The level becomes CLI deny flags: suggest blocks Write/Edit/Bash,
  auto blocks Bash, full blocks nothing at the CLI.
- API keys (OpenRouter, OpenAI, Gemini, Anthropic API...): no native tools. The hub stands in with
  vault file tools, skills, web search/fetch and the user's MCPs, and refuses writes on `suggest`
  (mcp_hub._builtin_tools). Since 05/11/2026 such a run also gets a real terminal (naota_terminal,
  naota_process) in the brain, but only at `full` AND only when the Claude engine it replaces was
  allowed Bash (`cli_cho_bash`). Swapping the brain to an API key therefore grants exactly what
  Claude Code would have had: a loop stays isolated, auto/suggest jobs get no shell, a full job
  (an ffmpeg video build, say) does.

Every engine keeps ClaudeSDK's event contract so no caller changes: query() yields dicts typed
tool_call / final / error / usage. The API path streams many "text" pieces; they are joined here
into ONE final, because background callers only read the final.
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import time
from collections.abc import AsyncIterator

import config as cfgmod
import model_routing
import plan_ban

CLAUDE = 'anthropic-cli'
CODEX = 'openai-oauth'
GROK_CLI = 'grok-cli'
ANTIGRAVITY = 'antigravity-cli'
API_PROVIDERS = (
    'openrouter',
    'openai',
    'gemini',
    'groq',
    'deepseek',
    'anthropic-api',
    'ollama',
    'ollama-local',
    'openai-compat',
    'anthropic-compat',
    'muse',
)

# Subscription engines. Their quota belongs to the signed-in account, not to a model.
_PLAN_PROVIDERS = (CLAUDE, CODEX, GROK_CLI, ANTIGRAVITY)

# Where each API provider keeps its key inside settings["model"].
# ollama-local, openai-compat and anthropic-compat are usable once their ADDRESS is set; the key
# may well be empty (a bare Ollama or a private endpoint has no auth). muse takes the gateway's
# admin key, which can also come from the gateway's own config.json, and is usable once connected.
_KEY_FIELD = {
    'openrouter': 'openrouter_key',
    'openai': 'openai_api_key',
    'gemini': 'gemini_api_key',
    'groq': 'groq_api_key',
    'deepseek': 'deepseek_api_key',
    'anthropic-api': 'anthropic_api_key',
    'ollama': 'ollama_key',
    'ollama-local': 'ollama_local_key',
    'openai-compat': 'openai_compat_key',
    'anthropic-compat': 'anthropic_compat_key',
    'muse': 'muse_key',
}

# Naota level -> Codex sandbox. The live mapping is `claude_cli.codex_sandbox_cho_mode` (it also
# honours NAOTA_CODEX_SANDBOX); this table stays for older code that reads the level names.
_CODEX_SANDBOX = {'suggest': 'read-only', 'auto': 'workspace-write', 'full': None}

# A CLI that lost its sign-in does not send an error event: Claude Code turns the failed result
# into a short FINAL ("Not logged in · Please run /login"). If the fallback chain trusted that
# final, the next link would never run. Real case: a machine signed in to Gemini only, background
# model left on Claude, and every self-learning round died on that sentence while the log only said
# the manifest could not be parsed. Kept in step BY HAND with connect_health._ENGINE_AUTH_PATTERNS:
# no import, so this module still tests on its own (tests/python/test_aux_fallback.py).
_AUTH_FINAL_PATTERNS = (
    'please run /login',
    'not logged in',
    'invalid api key',
    'api key not found',
    'failed to authenticate',
    'oauth session expired',
    'oauth token has expired',
    'could not be refreshed',
    'refresh token was already used',
    'log out and sign in again',
)
# Sign-in complaints are always short. A longer final is real content and is never suspected.
_AUTH_FINAL_MAX = 400

# `fn(settings) -> [provider id, ...]`: the providers the Models page counts as signed in. main sets
# it at import (main._routing_connected_ids). Left None when this module runs alone, and the chain
# then follows the saved order only.
CONNECTED_IDS = None

# `fn(engine, provider, level)`: puts a step's effort on a Codex / Grok Build / Antigravity link
# (main._link_effort, set at import). Without it those links ran at the CLI default whatever level
# the step asked for. None when running alone: the links keep their default.
LINK_EFFORT = None


def _apply_link_effort(links: list, provider: str, level: str) -> list:
    if LINK_EFFORT is None or level in ('', 'off', None):
        return links
    for link in links:
        try:
            LINK_EFFORT(link, provider, level)
        except Exception as exc:  # noqa: BLE001 - a depth setting is never worth losing the link
            print(
                f'[aux] could not set effort {level} on {provider}: {type(exc).__name__}: {exc}',
                file=sys.stderr,
            )
    return links


def final_loi_dang_nhap(text: str | None) -> bool:
    """True when a CLI final is only the engine saying it is signed out."""
    body = (text or '').strip()
    short_enough = 0 < len(body) <= _AUTH_FINAL_MAX
    return short_enough and any(pattern in body.lower() for pattern in _AUTH_FINAL_PATTERNS)


# Wall-clock cap for one background run (reminder/cron, Kanban job, workflow step). Fixed caps of
# 300-600 s used to cut real jobs in half (11 Meta Ads sections plus a Sheet write plus Telegram).
# A hung run is caught far earlier by the engine's idle watchdog, so the default is no cap at all;
# a positive NAOTA_BG_MAX_WALL_S sets one. Kanban runs hold their lease by heartbeat, not by this
# number, and the Stop button on the Tasks page still ends any run.
BG_MAX_WALL_S_DEFAULT = 0


def bg_max_wall_s() -> int:
    """Seconds one background run may last; 0 means no cap (engines test `if max_wall_s`)."""
    raw = os.getenv('NAOTA_BG_MAX_WALL_S') or '0'
    try:
        seconds = int(float(raw))
    except ValueError:  # junk in the variable counts as unset
        seconds = 0
    return max(seconds, 0) or BG_MAX_WALL_S_DEFAULT


# ---- Strongest free OpenRouter model (the last resort of the background router) ----
# OpenRouter's free list changes all the time, so models are scored instead of pinned: model family
# first (earlier in this tuple = stronger), then the parameter count in the id, then context size.
_FREE_FAMILY_RANK = (
    'deepseek-r1',
    'deepseek',
    'qwen3',
    'qwen',
    'llama-4',
    'llama-3.3',
    'llama',
    'glm',
    'gemini',
    'mistral',
    'kimi',
)
# Remembered for six hours so a fallback does not call the models API every time.
_OR_FREE_CACHE = {'ts': 0.0, 'model': ''}
_OR_FREE_TTL = 6 * 3600
_OR_MODELS_URL = 'https://openrouter.ai/api/v1/models'
_OR_FREE_GUESS = 'deepseek/deepseek-chat:free'


def _score_free_model(model_id: str | None, context_length: int = 0) -> tuple[int, int, int]:
    lowered = (model_id or '').lower()
    family_points = next(
        (
            len(_FREE_FAMILY_RANK) - rank
            for rank, family in enumerate(_FREE_FAMILY_RANK)
            if family in lowered
        ),
        0,
    )
    billions = max((int(found) for found in re.findall(r'(\d{1,4})b\b', lowered)), default=0)
    return (family_points, billions, context_length)


async def _openrouter_catalog(key: str) -> list:
    """OpenRouter's model list, or [] when it cannot be fetched."""
    try:
        import httpx

        auth = {}
        if key:
            auth['Authorization'] = f'Bearer {key}'
        async with httpx.AsyncClient(timeout=20) as client:
            reply = await client.get(_OR_MODELS_URL, headers=auth)
            reply.raise_for_status()
            return (reply.json() or {}).get('data') or []
    except Exception as exc:  # noqa: BLE001 - offline: fall back to the guess below
        print(f'[aux router] OpenRouter model list unavailable: {exc}', file=sys.stderr)
        return []


async def pick_openrouter_free(key: str = '') -> str:
    """The strongest free model OpenRouter lists now; a common free id when the list is out of reach."""
    started = time.time()
    if _OR_FREE_CACHE['model'] and started - _OR_FREE_CACHE['ts'] < _OR_FREE_TTL:
        return _OR_FREE_CACHE['model']  # still fresh
    winner, top_score = '', (-1, -1, -1)
    for entry in await _openrouter_catalog(key):
        model_id = entry.get('id') or ''
        if not model_id.endswith(':free'):
            continue
        score = _score_free_model(model_id, int(entry.get('context_length') or 0))
        if score > top_score:
            winner, top_score = model_id, score
    winner = winner or _OR_FREE_GUESS
    _OR_FREE_CACHE.update(ts=started, model=winner)
    return winner


# Jobs Naota starts by itself. On an Automatic background model they take the LIGHT pick; anything
# the owner handed over (reminder, loop, Kanban dispatch, workflow, ingest) takes the MID pick.
# See model_routing.background_spec.
LIGHT_TAGS = (
    'next-prompt',
    'learn',
    'reply-policy',
    'habit-coach',
    'web-watch-summary',
    'incident-triage',
    'agent-judge',
    'auto-learning',
    'curator',
    # naota_scout with effort="quick" (scout.py); a careful scout is tagged "scout" and runs MID.
    'scout-quick',
)


def tier_for_tag(tag: str | None) -> str:
    label = str(tag or '')
    for light in LIGHT_TAGS:
        if label == light or label.startswith((light + '-', light + ':')):
            return 'light'
    return 'mid'


def _rung_model(model_cfg: dict, provider: str, tier: str, start_model: str) -> str:
    """Model an Automatic background job uses right now (job_scorecard.py).

    While a job is scored, its own rung on the provider's ladder; otherwise the tier's starting rung,
    shifted by what the owner asked for. With no ladder yet (nothing picked, or the brain was unsure)
    the answer stays `start_model`."""
    try:
        import job_scorecard

        picks = model_routing.background_picks(model_cfg, provider).get('ladder') or []
        ladder = [name for name in picks if name]
        if not ladder:
            return start_model  # nothing picked yet
        own_model = model_routing.profile(model_cfg, provider)['model']
        full_ladder = [*ladder] if own_model in ladder else [*ladder, own_model]
        job_scorecard.remember_ladder(provider, full_ladder)
        card = job_scorecard.active()
        if card is not None:
            return card.choose(provider, ladder, tier, own_model, start_model)
        anchor = full_ladder.index(start_model) if start_model in full_ladder else None
        position = job_scorecard.start_index(tier, len(full_ladder), job_scorecard.intent(), anchor)
        return full_ladder[position]
    except Exception as exc:  # noqa: BLE001 - scoring must never stop a background job
        print(f'[aux] scorecard: {type(exc).__name__}: {exc}', file=sys.stderr)
        return start_model


# Words that blame the model itself (the plan lacks it, it was withdrawn) rather than the account.
_MODEL_REFUSAL_WORDS = (
    'not found',
    'does not exist',
    'not supported',
    'no access',
    'unknown model',
    'invalid model',
)


def _active_scorecard():
    """The scorecard of the job running now, or None (also when job_scorecard cannot load)."""
    try:
        import job_scorecard

        return job_scorecard.active()
    except Exception:  # noqa: BLE001 - no scorecard simply means nothing is scored
        return None


def _score_link(link, error=None) -> None:
    """Report to the running job's scorecard which link answered, or why one failed."""
    card = _active_scorecard()
    if card is None:
        return
    with contextlib.suppress(Exception):
        rung = getattr(link, 'model', None) or ''
        if error is not None:
            lowered = str(error).lower()
            # A refused or unusable model is about this rung; sign-in, quota, outages are not.
            blames_model = 'model' in lowered and any(w in lowered for w in _MODEL_REFUSAL_WORDS)
            card.link_failed(rung, quota=not blames_model and cooldown_for(error) > 0)
        else:
            card.link_answered(rung)


# Event type -> the two token counters it carries.
_TOKEN_FIELDS = {'final': ('tokens_in', 'tokens_out'), 'usage': ('input', 'output')}


def _score_tokens(event: dict) -> None:
    card = _active_scorecard()
    if card is None or not isinstance(event, dict):
        return
    with contextlib.suppress(Exception):
        fields = _TOKEN_FIELDS.get(event.get('type'))
        if fields:
            card.add_tokens(sum(event.get(name) or 0 for name in fields))


def _settings_or_read(settings: dict | None) -> dict:
    return settings if settings is not None else cfgmod.read_settings()


def _model_section(settings: dict | None) -> dict:
    return _settings_or_read(settings).get('model', {}) or {}


def read_spec(settings: dict | None = None, tag: str | None = None) -> dict:
    """{'provider', 'model'} of the background model.

    Old settings carry only 'model' (always a Claude alias), so a missing provider means
    anthropic-cli, as it always did. `tag` names the job and so the tier an Automatic background
    model runs at (tier_for_tag).

    BUDGET BRAKE: when this month's spend is over the owner's cap and the auto-brake is on,
    background work may not spend more cash. It does not stop; it moves to a path not billed per
    token (a signed-in plan, or OpenRouter's free models). Chat is never touched: only the work
    that spends while nobody is watching is lowered."""
    current = _settings_or_read(settings)
    tier = tier_for_tag(tag)
    picked = model_routing.background_spec(current.get('model', {}) or {}, tier)
    spec = {'provider': picked.get('provider') or CLAUDE, 'model': picked.get('model') or ''}
    if picked.get('auto'):
        spec['model'] = _rung_model(
            current.get('model', {}) or {}, spec['provider'], tier, spec['model']
        )
    if spec['provider'] not in API_PROVIDERS:
        return spec  # plans cost the same whatever they run, so the brake leaves them alone
    try:
        import usage_saving

        braking = usage_saving.dang_phanh().get('bat')
    except Exception:  # noqa: BLE001 - without the module, run as before
        braking = False
    return _cheap_spec(current, spec) if braking else spec


def _cheap_spec(current: dict, spec: dict) -> dict:
    """Where braked background work goes: a signed-in plan first, OpenRouter's free models last.

    `availability` says yes to anthropic-cli without looking for the `claude` binary (unlike the
    Codex branch). Asking it alone would always stop at the first plan, and on a machine without
    Claude Code the brake would push background work onto an engine that cannot start. So the
    binary is checked directly as well."""
    for plan in (CLAUDE, CODEX):
        if availability({'provider': plan}, current)[0] and _co_binary(plan):
            return {'provider': plan, 'model': ''}
    if api_key_for('openrouter', current):
        # An empty OpenRouter model means: pick the strongest free one at run time (_ApiAuxEngine.query).
        return {'provider': 'openrouter', 'model': ''}
    return spec  # nothing cheaper exists: keep the job alive on what it had


# Plan CLIs whose binary can be looked up, by the claude_cli finder that locates it.
_BINARY_FINDERS = {CLAUDE: 'find_claude_cli', CODEX: 'find_codex_cli'}


def _co_binary(provider: str) -> bool:
    """Whether that CLI engine really exists on this machine. Any doubt counts as no."""
    finder = _BINARY_FINDERS.get(provider)
    if finder is None:
        return False
    try:
        import claude_cli

        return bool(getattr(claude_cli, finder)())
    except Exception:  # noqa: BLE001 - cannot tell, so assume missing and let the next link try
        return False


def main_spec(settings: dict | None = None) -> dict:
    """{'provider', 'model'} of the MAIN model picked on the Models page.

    A trimmed copy of main._effective_main: importing main here would be circular. It is the backup
    link for background work: with the background model left empty it defaults to Claude, and on a
    machine signed in only to Gemini or OpenAI that would die while the main brain works fine."""
    model_cfg = _model_section(settings)
    chosen = model_cfg.get('main') or {}
    if chosen.get('provider'):
        return {'provider': chosen['provider'], 'model': chosen.get('model') or ''}
    legacy = model_cfg.get('engine')
    if legacy == 'openrouter':
        return {'provider': 'openrouter', 'model': model_cfg.get('openrouter_model') or ''}
    provider = 'anthropic-api' if legacy == 'anthropic-api' else CLAUDE
    return {'provider': provider, 'model': model_cfg.get('claude_model') or ''}


def is_claude(spec: dict | None) -> bool:
    return (spec or {}).get('provider', CLAUDE) == CLAUDE


# Self-declared endpoints: usable once a base URL is set, the key may be empty.
_BASE_URL_FIELD = {
    'openai-compat': 'openai_compat_base',
    'anthropic-compat': 'anthropic_compat_base',
}


def api_key_for(provider: str, settings: dict | None = None) -> str:
    key_field = _KEY_FIELD.get(provider)
    if not key_field:
        return ''  # not an API provider
    model_cfg = _model_section(settings)
    base_field = _BASE_URL_FIELD.get(provider)
    if base_field:
        # A base URL is enough; with no key the endpoint gets the placeholder "none".
        if not (model_cfg.get(base_field) or '').strip():
            return ''
        return model_cfg.get(key_field) or 'none'
    if provider == 'muse':
        import muse

        return (muse.admin_key(model_cfg) or 'none') if muse.connected(model_cfg) else ''
    if provider == 'ollama-local':
        # Ollama at home has no auth, so an empty key is normal. "local" is the same placeholder the
        # chat path uses; returning "" made Team turns say the engine was not ready and background
        # jobs answer "no API key".
        if not (model_cfg.get('ollama_local_endpoint') or '').strip():
            return ''
        return (model_cfg.get(key_field) or '').strip() or 'local'
    return model_cfg.get(key_field) or ''


# Each readiness probe below returns the reason the CLI cannot run, or '' when it can. Any
# exception while probing becomes the "could not check" sentence of _CLI_READINESS.
def _codex_ready() -> str:
    import claude_cli

    return '' if claude_cli.find_codex_cli() else 'Chưa cài Codex CLI (cần đăng nhập gói ChatGPT).'


def _grok_ready() -> str:
    import grok_cli

    status = grok_cli.auth_status()
    if status.get('connected'):
        return ''
    return status.get('error') or 'Grok Build CLI chưa sẵn sàng.'


def _antigravity_ready() -> str:
    import antigravity_cli

    if not antigravity_cli.find_antigravity_cli():
        return 'Chưa cài Antigravity CLI (`agy`) trên máy chạy Naota.'
    # The BACKGROUND variant (cached, refreshed on a thread), never auth_status(): this runs inside
    # async code (post-chat learning, Kanban, reminders, loops) and auth_status() asks `agy models`
    # for up to 80 s, freezing the whole app. "dang_kiem" means the first check has not finished
    # yet: let the run go, a real turn reports its own error.
    status = antigravity_cli.auth_status_nen()
    if status.get('connected') or status.get('dang_kiem'):
        return ''
    return status.get('error') or 'Antigravity CLI chưa đăng nhập Google.'


# CLI provider -> (probe, sentence when the probe itself breaks).
_CLI_READINESS = {
    CODEX: (_codex_ready, 'Không kiểm tra được Codex CLI.'),
    GROK_CLI: (_grok_ready, 'Không kiểm tra được Grok Build CLI.'),
    ANTIGRAVITY: (_antigravity_ready, 'Không kiểm tra được Antigravity CLI.'),
}


def _cli_availability(provider: str) -> tuple[bool, str]:
    probe, unknown = _CLI_READINESS[provider]
    try:
        reason = probe()
    except Exception:  # noqa: BLE001 - a probe that breaks proves nothing either way
        return False, unknown
    return not reason, reason


# Providers judged by an ADDRESS, not a key: a bare Ollama has no auth, so judging it by key would
# call every local-model agent "missing an API key" while it runs fine.
_ADDRESS_CHECKS = {
    'ollama-local': (
        'ollama_local_endpoint',
        'Chưa đặt địa chỉ Ollama - vào trang Models, tab Local Model.',
    ),
    'openai-compat': (
        'openai_compat_base',
        'Chưa đặt Base URL cho OpenAI Compatible - vào trang Models.',
    ),
    'anthropic-compat': (
        'anthropic_compat_base',
        'Chưa đặt Base URL cho Anthropic Compatible - vào trang Models.',
    ),
}


def availability(spec: dict | None, settings: dict | None = None) -> tuple[bool, str]:
    """(usable, reason when not). Lets the Models page warn BEFORE the owner picks a provider that is
    not signed in or has no key, instead of background work dying quietly later."""
    provider = (spec or {}).get('provider', CLAUDE)
    if provider == CLAUDE:
        return True, ''  # the caller's own engine: assumed ready
    if provider in _CLI_READINESS:
        return _cli_availability(provider)
    if provider in _ADDRESS_CHECKS:
        field, missing = _ADDRESS_CHECKS[provider]
        return (True, '') if _model_section(settings).get(field) else (False, missing)
    if provider == 'muse':
        import muse

        if muse.connected(_model_section(settings)):
            return True, ''
        return False, 'Muse chưa kết nối - vào trang Models, dán cookie một tài khoản Muse.'
    if provider not in API_PROVIDERS:
        return False, f'Provider lạ: {provider}'
    if api_key_for(provider, settings):
        return True, ''
    return False, f'Chưa có API key cho {provider} - vào trang Model dán key trước.'


# API provider -> the stem of its two stream functions in engine.py (`<stem>_stream` for a plain
# text turn, `<stem>_chat_with_mcp` when hub tools are offered).
_STREAM_STEM = {
    'openrouter': 'openrouter',
    'openai': 'openai',
    'gemini': 'gemini',
    'groq': 'groq',
    'deepseek': 'deepseek',
    'anthropic-api': 'anthropic',
    'ollama': 'ollama',
    'ollama-local': 'ollama_local',
    'openai-compat': 'openai_compat',
    'anthropic-compat': 'anthropic_compat',
    'muse': 'muse',
}

# The note appended to an API job's system prompt, stating what this engine really can and cannot
# do. Without it the model only sees "tool X failed" and invents a plausible but wrong cause, most
# often blaming permissions, and the owner goes off to change a permission level that was fine.
_FACTS_OPEN = "\n\n[Sự thật hệ thống - năng lực của phiên này] Bạn đang chạy bằng engine API '"
_FACTS_TERMINAL = (
    'terminal thật (naota_terminal, chạy nền bằng background=true rồi xem bằng naota_process) '
    'với thư mục làm việc là brain, nên chạy được ffmpeg, python, script dựng video... như trên máy chủ; '
)
_FACTS_WEB_AND_HUB = (
    'tìm và đọc web (naota_web_search, naota_web_fetch; chưa thấy trong danh sách thì tìm bằng '
    'naota_search_tools rồi gọi qua naota_run_tool), các tool qua MCP Hub của Naota '
    '(gồm tool đọc/ghi file trong vault và mọi MCP người dùng đã đấu vào Naota). '
)
_FACTS_LACKS = 'Bạn KHÔNG có: '
_FACTS_NO_SHELL = (
    'lệnh máy (Bash/terminal - việc này không chạy ở mức Toàn quyền hoặc đã bị giới hạn công cụ), '
)
_FACTS_CLOSE = (
    'các connector gắn thẳng vào TÀI KHOẢN Claude - Gmail, Google Drive, Google Calendar '
    'gọi bằng tool native `mcp__<tên>__*` chỉ tồn tại trên engine Claude Code. '
    'Nếu việc được giao cần một trong những thứ đó, hãy nói THẲNG là engine hiện tại '
    'không có công cụ ấy và chủ cần đổi model việc nền sang Claude Code. TUYỆT ĐỐI '
    'không mô tả chuyện này là bị chặn quyền hay thiếu quyền: '
    'mức quyền không liên quan, đây là chuyện engine nào có tool nào.'
)


def _engine_facts(provider: str, has_terminal: bool) -> str:
    has = _FACTS_TERMINAL + _FACTS_WEB_AND_HUB if has_terminal else _FACTS_WEB_AND_HUB
    lacks = _FACTS_LACKS if has_terminal else _FACTS_LACKS + _FACTS_NO_SHELL
    return f"{_FACTS_OPEN}{provider}', KHÔNG phải Claude Code. Bạn có: {has}{lacks}{_FACTS_CLOSE}"


def _release_terminal(session_id: str) -> None:
    """End of an API run with a terminal: drop the session's tool set from the hub cache, and remove
    its state folder when no background process is left (a live one keeps running and reports when
    done)."""
    with contextlib.suppress(Exception):
        import mcp_hub

        mcp_hub.bo_cache_phien(session_id)
    with contextlib.suppress(Exception):
        import coding_terminal

        coding_terminal.don_neu_ranh(session_id)


class _ApiAuxEngine:
    """A background engine on an API provider that honours ClaudeSDK's contract.

    Tools come from the hub (vault file tools plus MCP). The hub refuses writes on `suggest` by
    itself, so a read-only loop stays read-only on this engine too."""

    def __init__(
        self,
        provider,
        model,
        system_prompt=None,
        vault_root=None,
        mode='full',
        tag='aux',
        reasoning='off',
        api_key='',
        account_id='',
        terminal=False,
    ):
        self.provider = provider
        self.model = model
        # One link per account of the card, so the chain can move to key 2 when key 1 is spent.
        self.api_key = api_key or ''
        self.account_id = account_id or ''
        self.system_prompt = system_prompt
        self.vault_root = vault_root
        self.naota_mode = mode
        self.tag = tag
        self.reasoning = reasoning
        # API engines never resume a session; kept so the contract is complete.
        self.session_id = None
        # Whoever builds the engine decides from the Claude engine it replaces (`cli_cho_bash`);
        # the last guard here is that only a `full` run ever gets a terminal.
        self.terminal = (mode or 'full') == 'full' and bool(terminal)
        # Hub tools a gated workflow step may use, by name (mcp_hub.discover_all `tool_allowlist`).
        # None = whatever the level allows.
        self.tool_allowlist = None
        # Set when the step must not run at all; the turn reports this text instead of running.
        self.refuse = ''

    def is_available(self) -> bool:
        return bool(self.api_key or api_key_for(self.provider))

    def reset_session(self) -> None:
        self.session_id = None

    async def _resolve_openrouter_model(self, key: str) -> None:
        """An empty OpenRouter model means "the strongest free one". The owner can pin one in
        settings model.fallback_openrouter_model; the first automatic pick is saved into that same
        field so the owner can see what runs and change it."""
        try:
            current = cfgmod.read_settings()
            pinned = (
                (current.get('model', {}) or {}).get('fallback_openrouter_model') or ''
            ).strip()
            self.model = pinned or await pick_openrouter_free(key)
            if self.model and not pinned:
                current.setdefault('model', {})['fallback_openrouter_model'] = self.model
                cfgmod.write_settings(current)
        except Exception as exc:
            print(f'[aux router] free model pick failed: {exc}', file=sys.stderr)

    async def _discover_tools(self, mcp_hub, session):
        """(tools, route) offered by the hub for this run; empty when discovery fails."""
        # A run with a terminal also hands the hub its own workspace and coding context.
        workspace = {}
        if session is not None:
            workspace = {
                'workspace_root': list(session.workspace_roots),
                'coding_ctx_cua_phien': session,
            }
        try:
            return await mcp_hub.discover_all(
                self.naota_mode or 'full',
                vault_root=self.vault_root,
                tool_allowlist=self.tool_allowlist,
                **workspace,
            )
        except Exception as exc:
            print(f'[aux discover] {exc}', file=sys.stderr)
            return [], {}

    async def _setup_error(self, secret: str) -> str:
        """Why this run cannot start (no key, no free OpenRouter model), or '' when it can."""
        picks_free_model = self.provider == 'openrouter' and not self.model
        if secret and not picks_free_model:
            return ''
        import localefmt

        if not secret:
            return localefmt.chu(
                f'Chưa có API key cho {self.provider}.', f'No API key for {self.provider}.'
            )
        await self._resolve_openrouter_model(secret)
        if self.model:
            return ''
        return localefmt.chu(
            'Không chọn được model free OpenRouter.', 'Could not pick a free OpenRouter model.'
        )

    async def query(self, prompt: str) -> AsyncIterator[dict]:
        import engine as eng
        import mcp_hub

        if self.refuse:  # a gated step that may not run explains itself instead
            yield {'type': 'error', 'content': self.refuse}
            return
        secret = self.api_key or api_key_for(self.provider)
        cannot_start = await self._setup_error(secret)
        if cannot_start:
            yield {'type': 'error', 'content': cannot_start}
            return

        # `no_tools` (strip_tools) marks a text-only turn over untrusted input: the hub is never asked.
        tools, route, session, has_terminal = [], {}, None, False
        if not getattr(self, 'no_tools', False):
            session = self._terminal_context()
            tools, route = await self._discover_tools(mcp_hub, session)
            has_terminal = session is not None and 'naota_terminal' in route

        # Token saving, phase 3 (owner, 18/11/2026): at the saving levels part of the jobs on an API
        # key carry the short background rule set in place of CLAUDE.md (background_prompt.py).
        import background_prompt

        system_text = background_prompt.for_api(self.system_prompt or '', self.tag, prompt)
        system_text += _engine_facts(self.provider, has_terminal)
        messages = [{'role': 'system', 'content': system_text}] if system_text.strip() else []
        messages.append({'role': 'user', 'content': prompt})

        stem = _STREAM_STEM[self.provider]
        if tools:
            with_tools = getattr(eng, f'{stem}_chat_with_mcp')
            # A job with tools is the OWNER's work (task, loop, workflow, team), so it runs under the
            # owner's round cap (500 by default), not the 30 rounds of a customer bot. Before
            # 05/11/2026 API jobs stopped at round 30 and Sheet fills or video builds broke midway.
            events = eng.chay_trong_phien_coding(
                lambda: with_tools(secret, self.model, messages, self.reasoning, tools, route)
            )
        else:
            events = getattr(eng, f'{stem}_stream')(secret, self.model, messages, self.reasoning)

        # Text arrives in pieces; background callers read only the final, so it is sent once.
        pieces = []
        import turn_context

        counted_by_observer = False
        seen_requests = set()
        self.usage_request_count = 0

        def on_request(request: dict) -> None:
            nonlocal counted_by_observer
            counted_by_observer = True
            seen_requests.add(request.get('event_id'))
            self.usage_request_count = len(seen_requests)
            self._record_usage(request)

        in_execution = (turn_context.current() or {}).get('execution')
        previous_observer = eng.TEAM_REQUEST_OBSERVER.set(on_request if in_execution else None)
        try:
            async for event in events:
                kind = event.get('type')
                if kind == 'text':
                    pieces.append(event.get('content') or '')
                    continue
                if kind not in ('tool_call', 'error', 'usage'):
                    continue
                if kind == 'usage' and not counted_by_observer:
                    self.usage_request_count += 1
                    self._record_usage(event)
                yield event
                if kind == 'error':
                    return
        finally:
            eng.TEAM_REQUEST_OBSERVER.reset(previous_observer)
            if has_terminal:
                _release_terminal(session.session_id)
        yield {'type': 'final', 'content': ''.join(pieces)}

    def _terminal_context(self):
        """Terminal context for ONE background run, or None when this run gets no terminal.

        The working folder is the job's brain. Each run has its own session id
        (`nen-<tag>-<random>`), so its cwd, environment and background processes never mix with
        another job's. A finished background process reports to the owner's chat when the turn
        knows it (turn_context), else to the brain's Naota Core (`main._report_route`)."""
        if not (self.terminal and self.vault_root):
            return None
        try:
            import uuid
            from pathlib import Path

            import coding_ctx
            import turn_context

            root = str(Path(self.vault_root).resolve())
            if not Path(root).is_dir():
                return None
            slug = (
                re.sub(r'[^a-z0-9]+', '-', str(self.tag or 'aux').lower()).strip('-')[:40] or 'aux'
            )
            session_id = f'nen-{slug}-{uuid.uuid4().hex[:8]}'
            turn_info = turn_context.current() or {}
            owner_chat = str(turn_info.get('chat_id') or '') if turn_info.get('la_chu') else ''
            context = coding_ctx.CodingToolContext(
                session_id=session_id,
                workspace_root=root,
                workspace_roots=(root,),
                permission_mode=coding_ctx.FULL,
                chat_id=owner_chat,
            )
            with contextlib.suppress(Exception):
                import coding_checkpoint

                coding_checkpoint.luot_moi(session_id)
            return context
        except Exception as exc:
            print(f'[aux terminal] {type(exc).__name__}: {exc}', file=sys.stderr)
            return None

    def _record_usage(self, ev: dict) -> None:
        """Add this background request to the usage ledger.

        Every API-key background job passes here and nowhere else. Before this existed all the
        `usage_store.record` calls sat on the CHAT path, so the Usage page missed background tokens
        and, worse, the monthly cap and budget brake could not see the very spend they exist to stop.
        Best effort: a ledger failure must never kill the job."""
        try:
            import usage_store

            usage_store.record(
                self.provider,
                self.model,
                ev.get('input'),
                ev.get('output'),
                ev.get('cost'),
                request_id=ev.get('request_id'),
                event_id=ev.get('event_id'),
                cache_read=ev.get('cache_read'),
                cache_create=ev.get('cache_create'),
            )
        except Exception as exc:  # noqa: BLE001
            # usage_store may be the very thing that failed to import; then this is skipped too.
            with contextlib.suppress(Exception):
                usage_store.note_telemetry_error()
            print(f'[aux usage] not recorded: {type(exc).__name__}: {exc}', file=sys.stderr)


# ---- Resting broken links ----
# A link that just failed rests for a while so the next job does not pay again for the same dead
# model (a 504 can take 15 s to arrive). Memory only: a restart forgets, the right default after an
# update or a new key. Resting links are not dropped, they go to the END of the chain, so when all
# else fails the one waking soonest is still tried: background work must run, not die.
COOLDOWN_QUOTA_S = 5 * 60  # rate limit or quota: it comes back soon
COOLDOWN_DOWN_S = 30 * 60  # gateway errors and timeouts: outages last longer than a retry
COOLDOWN_ACCESS_S = 6 * 3600  # auth, missing model, no access: nobody fixes that in a minute
COOLDOWN_MAX_S = COOLDOWN_ACCESS_S  # no stated wait rests a link longer than the longest rule
_COOLDOWN: dict = {}  # rest key -> monotonic time the link may lead again
_COOL_CLASSES = ('ClaudeSDK', 'CodexCLI', 'GrokCLI', 'AntigravityCLI')

_NUMBER = r'(\d+(?:\.\d+)?)'
_RE_RETRY_AFTER = re.compile(
    r'retry[- ]?after\D{0,5}' + _NUMBER + r'\s*(ms|s|sec|seconds?|m|min|minutes?)?', re.I
)
_RE_TRY_AGAIN = re.compile(
    r'try again in\s*' + _NUMBER + r'\s*(ms|s|sec|seconds?|m|min|minutes?|h|hours?)', re.I
)

# (status codes, phrases, rest seconds), checked in this order when no wait time is stated.
_REST_RULES = (
    (
        r'\b(401|403|404)\b',
        (
            'not found',
            'does not exist',
            'no access',
            'permission',
            'unauthorized',
            'forbidden',
            'invalid api key',
            'invalid_api_key',
            'model_not_found',
            'mất đăng nhập',
            'not logged in',
        ),
        COOLDOWN_ACCESS_S,
    ),
    (
        r'\b429\b',
        (
            'quota',
            'rate limit',
            'rate_limit',
            'usage limit',
            'too many requests',
            'hết lượt',
            'hết hạn mức',
            'resource_exhausted',
        ),
        COOLDOWN_QUOTA_S,
    ),
    (
        r'\b(502|503|504|529)\b',
        (
            'timeout',
            'timed out',
            'deadline',
            'overloaded',
            'unavailable',
            'bad gateway',
            'không phản hồi',
        ),
        COOLDOWN_DOWN_S,
    ),
)


def _as_seconds(amount: str, unit: str) -> float:
    value = float(amount)
    unit = unit.lower() if unit else 's'
    if unit == 'ms':
        return value / 1000
    if unit[0] == 'h':
        return value * 3600
    if unit[0] == 'm':
        return value * 60
    return value


def cooldown_for(error: object) -> float:
    """How long to rest a link after `error`; 0 when the error says nothing about the link itself
    (a bad prompt, a failing tool). A wait the provider states (Retry-After, "try again in") wins."""
    message = str(error or '')
    for pattern in (_RE_RETRY_AFTER, _RE_TRY_AGAIN):
        found = pattern.search(message)
        if found:
            stated = _as_seconds(found.group(1), found.group(2) or 's')
            return min(COOLDOWN_MAX_S, max(1.0, stated))
    lowered = message.lower()
    for codes, phrases, seconds in _REST_RULES:
        if re.search(codes, lowered) or any(phrase in lowered for phrase in phrases):
            return seconds
    return 0.0  # nothing about the link itself


def _text_attr(obj, name) -> str:
    """`obj.name` when it is a non-empty string, else ""."""
    value = getattr(obj, name, None)
    return value if isinstance(value, str) and value else ''


def _cool_key(link) -> str:
    """provider:model(:account) for API links, class:model for CLI links, "" for anything else
    (such a link never rests)."""
    class_name = type(link).__name__
    # A plan engine pointed at one account carries `account_provider` (plan_accounts).
    kind = _text_attr(link, 'provider') or _text_attr(link, 'account_provider')
    kind = kind or (class_name if class_name in _COOL_CLASSES else '')
    if not kind:
        return ''
    account = _text_attr(link, 'account_id')
    model = getattr(link, 'model', '') or ''
    return f'{kind}:{model}:{account}' if account else f'{kind}:{model}'


# Plan CLI classes -> provider id, for a link not pointed at one account (no `account_provider`).
_PLAN_CLASS_PROVIDER = dict(zip(_COOL_CLASSES, _PLAN_PROVIDERS))


def _plan_provider_of(link) -> str:
    return _text_attr(link, 'account_provider') or _PLAN_CLASS_PROVIDER.get(type(link).__name__, '')


def _note_plan_limit(link, error) -> None:
    """A plan link was refused for running out of quota: turn the usage ring red and let Naota's own
    work wait, as chat does after a refused turn (main._limit_frame). Only chat used to record this,
    so background jobs could drain a plan while the ring stayed green. Same detector as chat: the
    plan's own sentence, or plain quota words for Grok and Antigravity, which print no fixed one.
    Never raises."""
    try:
        provider = _plan_provider_of(link)
        import limit_learner

        engine_hint = limit_learner.ENGINE_HINT_BY_PROVIDER.get(provider, '')
        if not engine_hint:
            return  # API keys are billed, they never hit a plan ceiling
        import plan_limits

        found = limit_learner.parse_subscription_limit(str(error or ''), engine_hint=engine_hint)
        model_name = getattr(link, 'model', '')
        model_name = model_name if isinstance(model_name, str) else ''
        if found is not None:
            plan_limits.ghi_het(engine_hint, float(found.reset_epoch or 0), model=model_name)
        elif engine_hint in (GROK_CLI, ANTIGRAVITY) and plan_limits.la_het_han_muc(error):
            plan_limits.ghi_het(engine_hint, model=model_name)
    except Exception as exc:  # noqa: BLE001 - a meter must never break routing
        print(
            f'[aux router] could not record the plan limit: {type(exc).__name__}: {exc}',
            file=sys.stderr,
        )


def _stated_reset(error: object) -> float:
    """Epoch when the provider says the quota comes back ("Resets in 111h48m", "resets 1am");
    0 when it does not say."""
    try:
        import limit_learner

        message = str(error or '')
        found = limit_learner.parse_subscription_limit(message)
        if found is not None and found.reset_epoch:
            return float(found.reset_epoch)
        wait = limit_learner._reset_seconds(message)
        return time.time() + wait if wait > 0 else 0.0
    except Exception:  # noqa: BLE001 - not knowing the reset just means a shorter rest
        return 0.0


def _resting(link, now: float) -> float:
    """Monotonic time a resting link wakes up; 0 when it is awake."""
    rest_key = _cool_key(link)
    wakes = _COOLDOWN.get(rest_key, 0.0) if rest_key else 0.0
    return wakes if wakes > now else 0.0


def _broken_final(ev: dict, name: str) -> tuple[str, bool] | None:
    """For a final that is really a failure: (error text, whether that text may report a locked
    account). None for a genuine final."""
    # The Claude sign-in refresh race: the session is NOT lost, but this run failed and a background
    # job cannot resend it, so the next link must run. Read the flag, not the wording, which was
    # rewritten for people.
    if ev.get('dua_token'):
        return f'{name} trùng lúc làm mới phiên đăng nhập (hai lượt cùng dùng một tài khoản)', False
    # A CLI that is signed out answers with a short final rather than an error (_AUTH_FINAL_PATTERNS).
    content = ev.get('content')
    if final_loi_dang_nhap(content):
        return f'{name} mất đăng nhập: ' + (content or '').strip()[:200], False
    # Claude Code closes a failed run (plan spent, API 429) with a final flagged `is_error` holding
    # the provider's message. Passed on as success it kept the next link idle and the job was marked
    # done with that message. Codex sends the same thing as an `error` event; both are handled alike.
    if ev.get('is_error'):
        said = (content or '').strip()[:300]
        return said or f"{name} kết thúc lỗi ({ev.get('subtype') or 'final'})", True
    return None


def _answers_available(link) -> bool:
    """`link.is_available()`, with a link that raises counted as unavailable."""
    try:
        return bool(link.is_available())
    except Exception:  # noqa: BLE001 - a broken probe is a no, the other links still count
        return False


def _link_label(link) -> str:
    """How a link is named in logs and error text."""
    return getattr(link, 'provider', None) or type(link).__name__


def _cooldown_note(link, provider: str) -> str:
    """'<provider> in cooldown (<n>s)' while `link` rests after an error, else ''."""
    clock = time.monotonic()
    wakes = _resting(link, clock)
    return f'{provider} in cooldown ({int(wakes - clock)}s)' if wakes > clock else ''


class _FallbackChain:
    """The background router: engines tried in turn. When one dies WHILE RUNNING (quota spent, CLI
    error, a silent stream with no final, not ready) the same prompt runs again on the next.

    `swap()` always meant "background work runs, it does not die", but it used to cover only BUILD
    failures (missing key or CLI). A run-time failure was final: Codex's "You've hit your usage
    limit" left a reminder posting a warning to Telegram and nothing else.

    Invisible to callers: reading an attribute reads the first link; SETTING one (max_wall_s...)
    sets it on EVERY link, so a backup engine also gets limits the caller sets after swap()."""

    def __init__(self, engines: list | None):
        object.__setattr__(self, '_links', [link for link in (engines or []) if link is not None])
        object.__setattr__(self, '_outcome', {})

    @staticmethod
    def _provider_model(link) -> tuple[str, str]:
        provider = getattr(link, 'account_provider', None) or getattr(link, 'provider', None)
        provider = provider or _PLAN_CLASS_PROVIDER.get(type(link).__name__) or CLAUDE
        return str(provider), str(getattr(link, 'model', None) or '')

    def last_run(self) -> dict[str, str]:
        return dict(object.__getattribute__(self, '_outcome') or {})

    def _remember(self, outcome: dict) -> None:
        object.__setattr__(self, '_outcome', outcome)

    @classmethod
    def _failure_record(
        cls, link, err_text: str, primary, primary_provider, primary_model, reason
    ) -> dict:
        if link is None:
            return {'provider': primary_provider, 'model': primary_model, 'error': err_text[:240]}
        provider, model = cls._provider_model(link)
        record = {'provider': provider, 'model': model, 'error': err_text[:240]}
        if primary is not None and link is not primary:
            record['fallback_from'] = primary_provider
            record['fallback_reason'] = str(reason or 'primary unavailable')[:240]
        return record

    def _all(self) -> list:
        return object.__getattribute__(self, '_links')

    def __getattr__(self, name: str):
        return getattr(self._all()[0], name)

    def __setattr__(self, name: str, value) -> None:
        for link in self._all():
            with contextlib.suppress(Exception):
                setattr(link, name, value)

    def is_available(self) -> bool:
        return any(_answers_available(link) for link in self._all())

    def reset_session(self) -> None:
        for link in self._all():
            with contextlib.suppress(Exception):
                link.reset_session()

    def _ordered_links(self):
        """Links in chain order, resting ones moved to the back (the soonest awake first)."""
        now = time.monotonic()
        awake, resting = [], []
        for link in self._all():
            (resting if _resting(link, now) else awake).append(link)
        resting.sort(key=lambda link: _resting(link, now))
        for link in resting:
            left = int(_resting(link, now) - now)
            print(
                f'[aux router] {_link_label(link)} rests {left} more s after its last error: tried last.',
                file=sys.stderr,
            )
        return awake + resting

    @staticmethod
    def _rest(link, error) -> None:
        _note_plan_limit(link, error)
        key, seconds = _cool_key(link), cooldown_for(error)
        if not (key and seconds):
            return
        _COOLDOWN[key] = time.monotonic() + seconds
        # A quota error on one API key rests that ACCOUNT for chat as well (model_routing), so the
        # next chat turn and the next job start on key 2 instead of paying for the dead key again.
        account = getattr(link, 'account_id', '')
        plan = _text_attr(link, 'account_provider')
        if plan and seconds != COOLDOWN_QUOTA_S:
            # A plan account rests for chat on quota only: a model the plan lacks, or an outage,
            # says nothing about the account.
            return
        if not (isinstance(account, str) and account):
            return
        # Plan engines (Codex, Grok, Claude) carry `account_provider`; API engines carry `provider`.
        provider = getattr(link, 'account_provider', None) or getattr(link, 'provider', '')
        # A plan that states its reset ("Resets in 111h48m") rests until then and survives a restart,
        # as in chat, so later jobs start on the next account rather than retrying every 5 minutes.
        wakes = _stated_reset(error) if plan else 0.0
        if wakes:
            model_routing.mark_rest(provider, account, until=wakes, persist=True)
        else:
            model_routing.mark_rest(provider, account, seconds=seconds)

    @classmethod
    def _trip_if_locked(cls, link, error) -> None:
        """The provider locked this link's plan account: trip the card's breaker (plan_ban), so the
        card's other accounts are skipped and the job moves to the next card. Never raises."""
        try:
            provider = cls._provider_model(link)[0]
            if provider in _PLAN_PROVIDERS and plan_ban.is_ban_error(error):
                account = getattr(link, 'account_id', '')
                plan_ban.trip(
                    provider, account if isinstance(account, str) and account else 'main', error
                )
        except Exception as exc:  # noqa: BLE001
            print(
                f'[aux router] could not trip the plan breaker: {type(exc).__name__}: {exc}',
                file=sys.stderr,
            )

    def _why_skipped(self, link, name: str) -> str:
        """Why link `link` is not even tried, or "" when it may run."""
        card = self._provider_model(link)[0]
        if plan_ban.paused(card):
            # Its provider locked an account of this plan card. No other account of the card runs
            # until the owner has looked (plan_ban); the next card of the chain still does.
            return f'{name}: {card} tạm ngắt vì một tài khoản bị khoá'
        if not link.is_available():
            return f'{name} không sẵn sàng'
        return ''

    def _note_failure(self, link, error, lock_text) -> None:
        _score_link(link, error)
        self._rest(link, error)
        self._trip_if_locked(link, lock_text)

    async def query(self, prompt: str) -> AsyncIterator[dict]:
        fail = 'chuỗi engine việc nền rỗng'
        # The error of the FIRST link that really ran: usually the one that explains the most.
        first_error = ''
        links = self._all()
        primary = links[0] if links else None
        primary_provider, primary_model = self._provider_model(primary) if links else ('', '')
        skip_reason = _cooldown_note(primary, primary_provider) if links else ''
        last_ran = None
        primary_error = ''
        self._remember({})
        for link in self._ordered_links():
            name = _link_label(link)
            is_primary = primary is not None and link is primary
            try:
                not_run = self._why_skipped(link, name)
                if not_run:
                    fail = not_run
                    skip_reason = skip_reason or not_run
                    continue
                last_ran = link
                answered, error, used_tool, hub_down = False, None, False, False
                # Only the engine's own error text may tell that the account was locked.
                lock_text = ''
                async for event in _query_retrying_hub(link, prompt, name):
                    kind = (event or {}).get('type')
                    if kind == 'tool_call':
                        used_tool = True
                    elif kind == 'error':
                        error = event.get('content') or f'{name} trả error'
                        lock_text = str(error)
                        hub_down = _required_hub_failed(error)
                        break
                    elif kind == 'final':
                        broken = _broken_final(event, name)
                        if broken is not None:
                            error, may_report_lock = broken
                            if may_report_lock:
                                lock_text = error
                            break
                    _score_tokens(event)
                    yield event
                    if kind == 'final':
                        answered = True
                if hub_down:
                    # The required hub did not come up. Every later link reaches its tools through
                    # that same hub, so going on would run blind and report a fake success: stop the
                    # chain with the error as is (claude_cli.codex_error_text puts the cause first).
                    print(
                        f'[aux router] {name}: required hub is down, chain stopped.',
                        file=sys.stderr,
                    )
                    # Keep the earlier link's error too (Claude's plan ran out, say): tasks._het_luot
                    # reads it to postpone until the plan reopens. The hub cause leads because the
                    # error cell gets cut.
                    if is_primary and not primary_error:
                        primary_error = str(error)
                    self._remember(
                        self._failure_record(
                            link,
                            str(error),
                            primary,
                            primary_provider,
                            primary_model,
                            primary_error or skip_reason or first_error,
                        )
                    )
                    yield {
                        'type': 'error',
                        'content': error + (f' | {first_error}' if first_error else ''),
                    }
                    return
                if answered:
                    _COOLDOWN.pop(_cool_key(link), None)  # answered, so any earlier rest is over
                    _score_link(link)
                    provider, model = self._provider_model(link)
                    outcome = {'provider': provider, 'model': model}
                    if not is_primary and primary is not None:
                        outcome['fallback_from'] = primary_provider
                        outcome['fallback_reason'] = str(
                            first_error or skip_reason or 'primary unavailable'
                        )[:240]
                    self._remember(outcome)
                    return
                fail = error or f'{name} kết thúc mà không có final'
                if is_primary and not primary_error:
                    primary_error = str(fail)
                self._note_failure(link, fail, lock_text)
                if used_tool:
                    # (spec 2.7) This link already called a tool before it broke. Running the prompt
                    # again elsewhere could send the message or publish the post twice, so the chain
                    # stops and says why. This is what lets `full` jobs have a fallback chain at all.
                    print(
                        f'[aux router] {name} broke AFTER calling a tool: stopped, not rerun on another engine.',
                        file=sys.stderr,
                    )
                    self._remember(
                        self._failure_record(
                            link,
                            str(fail),
                            primary,
                            primary_provider,
                            primary_model,
                            primary_error or skip_reason or first_error,
                        )
                    )
                    tail = f' | {first_error}' if first_error and first_error != str(fail) else ''
                    yield {'type': 'error', 'content': str(fail) + tail}
                    return
            except Exception as exc:
                fail = f'{name}: {type(exc).__name__}: {exc}'
                if is_primary and not primary_error:
                    primary_error = str(fail)
                self._note_failure(link, fail, fail)
            print(
                f'[aux router] {name} failed, trying the next link. Cause: {str(fail)[:300]}',
                file=sys.stderr,
            )
            first_error = first_error or str(fail)
        # Chain exhausted: report the FIRST error and the last. With only the last ("openrouter not
        # ready") Claude's "plan used up" from the first link was lost, and the job queue could not
        # postpone to when the plan reopens (tasks._het_luot reads that sentence).
        last = str(fail)
        summary = last if (not first_error or first_error == last) else f'{first_error} | {fail}'
        self._remember(
            self._failure_record(
                last_ran,
                summary,
                primary,
                primary_provider,
                primary_model,
                primary_error or skip_reason,
            )
        )
        yield {'type': 'error', 'content': summary}


_RUN_INFO_KEYS = ('provider', 'model', 'fallback_from', 'fallback_reason')


def execution_info(engine, configured: dict | None = None) -> dict:
    """The provider and model that really ran, with fallback details, for one engine or chain."""
    run = {}
    if isinstance(engine, _FallbackChain):
        run = engine.last_run()
        links = engine._all()
        if not run.get('provider') and links:
            provider, model = _FallbackChain._provider_model(links[0])
            run = {'provider': provider, 'model': model}
    elif engine is not None:
        provider, model = _FallbackChain._provider_model(engine)
        run = {'provider': provider, 'model': model}
    if isinstance(configured, dict):
        if not run.get('provider'):
            run['provider'] = str(configured.get('provider') or CLAUDE)
            if not run.get('model'):
                run['model'] = str(configured.get('model') or '')
        wanted = str(configured.get('provider') or '').strip()
        ran = run.get('provider')
        if 'fallback_from' not in run and wanted and ran and ran != wanted:
            run['fallback_from'] = wanted
            run.setdefault('fallback_reason', 'configured provider unavailable')
    kept = {}
    for key, value in run.items():
        if key in _RUN_INFO_KEYS and (value != '' or key in ('provider', 'model')):
            kept[key] = value
    return kept


def cli_cho_bash(cli: object) -> bool:
    """Whether the Claude engine this background run replaces may use Bash.

    Every safety call of background work (an isolated loop, a task's abilities, a reminder's level)
    is already baked into `allowed_tools` / `disallowed_tools` on the Claude engine. API engines read
    those same two fields to decide on a terminal, so swapping the brain to an API key can never
    open a shell where Claude Code had none."""
    blocked = getattr(cli, 'disallowed_tools', None) or []
    allowed = getattr(cli, 'allowed_tools', None)
    return 'Bash' not in blocked and (allowed is None or 'Bash' in allowed)


def _level_of(cli, mode: str | None) -> str:
    return mode or getattr(cli, 'naota_mode', None) or 'full'


def _tag_of(cli, tag: str | None) -> str:
    return tag or getattr(cli, 'tag', 'aux')


def _api_link(cli, provider, model, mode, tag, reasoning='off', key='', account=''):
    """An `_ApiAuxEngine` standing in for the Claude engine `cli`, with its prompt, brain and level."""
    level = _level_of(cli, mode)
    return _ApiAuxEngine(
        provider=provider,
        model=model,
        system_prompt=getattr(cli, 'system_prompt', None),
        vault_root=getattr(cli, 'naota_vault', None),
        mode=level,
        tag=_tag_of(cli, tag),
        reasoning=reasoning,
        api_key=key,
        account_id=account,
        terminal=level == 'full' and cli_cho_bash(cli),
    )


def _build_api(spec: dict, claude_cli_obj, mode: str | None, tag: str | None):
    return _api_link(claude_cli_obj, spec['provider'], spec.get('model') or '', mode, tag)


def _hub_enabled() -> bool:
    return bool(cfgmod.read_settings().get('mcp', {}).get('hub', True))


def _build_codex(spec: dict, claude_cli_obj, mode: str | None, tag: str | None, codex_profile=None):
    import claude_cli

    base = claude_cli_obj
    wanted_model = spec.get('model') or None
    codex = claude_cli.CodexCLI(
        cwd=getattr(base, 'cwd', None),
        tag=_tag_of(base, tag),
        model=wanted_model,
        instructions=getattr(base, 'system_prompt', None),
    )
    # Codex has no per-call allowlist like Claude, so the level is enforced by its own sandbox.
    # `codex_sandbox_cho_mode` also reads NAOTA_CODEX_SANDBOX: inside Docker bubblewrap cannot run,
    # so the sandbox would not be "stricter" but dead, and that flag is the way out.
    codex.sandbox = claude_cli.codex_sandbox_cho_mode(_level_of(base, mode))
    codex.vault_root = getattr(base, 'naota_vault', None)  # images Codex draws land in the brain
    if codex_profile:
        try:
            codex.profile = codex_profile()  # the naota profile is what shows Naota's MCPs to Codex
        except Exception as exc:
            print(f'[aux codex profile] {exc}', file=sys.stderr)
    # Send the turn key (X-Naota-Turn) on every query, as a chat turn does (main._apply_codex_hub):
    # without it a Codex reminder or Kanban job reached the hub as "nobody", naota_team op=dispatch
    # refused it and the team never woke. Only when the profile's `naota` entry IS the hub; an
    # override under mcp_servers.naota with no hub entry would be a broken half entry.
    try:
        codex.hub_turn = bool(codex.profile) and _hub_enabled()
    except Exception as exc:  # noqa: BLE001 - no key just means "nobody", never a broken job
        print(f'[aux codex turn] {exc}', file=sys.stderr)
    # Brain and level travel as `-c mcp_servers.naota.http_headers.*` overrides, meaningful only
    # when `naota` is the hub. Without that entry a header override alone makes a half entry with no
    # `url`; Codex then refuses its config ("invalid transport in mcp_servers.naota") and the job
    # never starts. Same rule as `hub_turn`.
    try:
        import mcp_hub

        if codex.hub_turn:
            mcp_hub.dat_codex_vault(codex.extra_config, getattr(base, 'naota_vault', None))
            # The level of this job, which may be lower than the profile's `full` (mcp_hub.dat_codex_mode).
            mcp_hub.dat_codex_mode(codex.extra_config, _level_of(base, mode))
    except Exception as exc:
        print(f'[aux codex vault] {exc}', file=sys.stderr)
    # Scheduled background work makes the hub mandatory and turns off the ChatGPT apps
    # (mcp_hub.CODEX_REQUIRED_KEY). Chat never comes here and Codex workflows build their own
    # engine (main._workflow_agent_helpers), so only the lanes of la_viec_nen_theo_lich change.
    try:
        if codex.profile and la_viec_nen_theo_lich(codex.tag) and _hub_enabled():
            import mcp_hub

            mcp_hub.dat_codex_hub_bat_buoc(codex.extra_config)
            mcp_hub.dat_codex_tat_app(codex.extra_config)
    except Exception as exc:
        print(f'[aux codex hub] {exc}', file=sys.stderr)
    # Background runs never get fast mode: pin the normal tier, or a config.toml carrying
    # service_tier = "priority" would make every scheduled run a fast one.
    codex.extra_config[:] = [
        item for item in codex.extra_config if not str(item).startswith('service_tier=')
    ]
    codex.extra_config.append('service_tier="default"')
    return codex


# Run labels of SCHEDULED background work: reminders, loops and Kanban ("dispatch:<id>:<suffix>").
# A "-main" suffix from the older main-brain link is still accepted so old labels read the same.
_SCHEDULED_TAGS = ('reminder', 'loop')


def la_viec_nen_theo_lich(tag: str | None) -> bool:
    label = str(tag or '').strip().removesuffix('-main')
    # A reminder's own run is labelled "reminder:<id>" so that one run can be stopped.
    return label in _SCHEDULED_TAGS or label.startswith(('dispatch:', 'reminder:'))


def _required_hub_failed(text: object) -> bool:
    try:
        import claude_cli

        return claude_cli.codex_loi_hub_bat_buoc(text)
    except Exception:  # noqa: BLE001 - unknown means "not that failure"
        return False


# One more try when the required hub answered late. Codex quits on that error BEFORE calling the
# model, so a rerun costs no model turn and cannot repeat an action; without it the run was lost
# until the schedule's next slot. The pause lets the hub finish whatever slowed it (connector
# discovery for several sessions opening in the same minute). A second failure goes up unchanged
# and stops the chain as before.
HUB_RETRY_WAIT_S = 30.0


async def _query_retrying_hub(e, prompt, name=''):
    """`e.query(prompt)`, run again once when its first meaningful event is the required-hub error."""
    import asyncio

    for first_try in (True, False):
        events = e.query(prompt)
        under_way = retry = False
        try:
            async for event in events:
                kind = (event or {}).get('type')
                if (
                    kind == 'error'
                    and first_try
                    and not under_way
                    and _required_hub_failed(event.get('content'))
                ):
                    retry = True
                    break
                if kind in ('text', 'tool_call', 'tool_result', 'final'):
                    under_way = True
                yield event
        finally:
            closer = getattr(events, 'aclose', None)
            # A stream that will not close must not hide the run's own result.
            with contextlib.suppress(Exception):
                if closer is not None:
                    await closer()
        if not retry:
            return
        print(
            f'[aux router] {name or type(e).__name__}: required hub was late, '
            f'one more try in {int(HUB_RETRY_WAIT_S)} s.',
            file=sys.stderr,
        )
        await asyncio.sleep(HUB_RETRY_WAIT_S)


def _plan_cli_link(module, engine_class, spec, base, mode, tag, log_name):
    """A Grok Build or Antigravity engine standing in for `base`, with the hub wired into its brain.

    The level goes into the CLI itself (Grok's `--deny` flags, `agy`'s weaker `--sandbox` plus a
    prompt note); money, orders and publishing are still fenced by the MCP Hub. The hub entry is
    always built by the CLI module's own `hub_entry()`, never by hand: Grok reads the key `url`,
    `agy` reads `serverUrl`, and a swapped key silently leaves the engine with no Naota tool at
    all, which happened to `agy` for several releases."""
    level = _level_of(base, mode)
    wanted_model = spec.get('model') or None
    link = engine_class(
        cwd=getattr(base, 'cwd', None),
        tag=_tag_of(base, tag),
        model=wanted_model,
        instructions=getattr(base, 'system_prompt', None),
    )
    link.mode = level
    vault = getattr(base, 'naota_vault', None) or getattr(base, 'cwd', None)
    if not vault:
        return link
    try:
        import mcp_hub

        entry = None
        if _hub_enabled():
            url = mcp_hub.hub_url()
            token = mcp_hub.hub_token()
            headers = {
                'Authorization': f'Bearer {token}',
                'X-Naota-Mode': level,
                'X-Naota-Vault': mcp_hub.vault_header_value(vault),
            }
            entry = module.hub_entry(url, headers)
        module.ghi_mcp_settings(vault, entry)
    except Exception as exc:
        print(f'[aux {log_name} mcp] {exc}', file=sys.stderr)
    return link


def _build_grok(spec: dict, claude_cli_obj, mode: str | None, tag: str | None):
    """Background or agent engine on Grok Build CLI (`grok`); `grok_cli.permission_cho_mode` fails
    closed, an unknown level gets the strictest flags."""
    import grok_cli

    return _plan_cli_link(grok_cli, grok_cli.GrokCLI, spec, claude_cli_obj, mode, tag, 'grok')


def _build_antigravity(spec: dict, claude_cli_obj, mode: str | None, tag: str | None):
    """Background or agent engine on Antigravity CLI (`agy`). Its levels are genuinely weaker than
    Grok's: there is no per-tool deny flag, `suggest` is only `--sandbox` plus a prompt note (see
    `antigravity_cli.co_quyen_cho_mode`)."""
    import antigravity_cli

    return _plan_cli_link(
        antigravity_cli,
        antigravity_cli.AntigravityCLI,
        spec,
        claude_cli_obj,
        mode,
        tag,
        'antigravity',
    )


def apply(deps, cli, mode: str | None = None, tag: str | None = None):
    """For background callers once their Claude engine is built.

    main injects deps.aux_swap. Without it (unit tests with minimal deps) only the model is set, the
    old way, so those tests and the behaviour stay the same."""
    swapper = getattr(deps, 'aux_swap', None)
    if swapper:
        return swapper(cli, mode=mode, tag=tag)
    model_getter = getattr(deps, 'aux_model', None)
    if model_getter:
        cli.model = model_getter() or None
    return cli


def _make_text_only(link) -> bool:
    """Take every tool away from one link for this turn; False when that cannot be done."""
    if isinstance(link, _ApiAuxEngine):
        link.no_tools = True
        return True
    import claude_cli

    if isinstance(link, claude_cli.CodexCLI):
        claude_cli.codex_text_only(link)
        return True
    import grok_cli

    if isinstance(link, grok_cli.GrokCLI):
        grok_cli.ghi_mcp_settings(link.cwd, None)
        return True
    return False


def strip_tools(engine, base):
    """Turn a swapped engine (or chain) TEXT-ONLY: no hub, no MCP of any kind.

    For turns whose prompt carries untrusted text (the group reply judge and its self-review). A
    stranger can write instructions into a group message; the prompt fences them as data, but the
    only real wall is a model with nothing to call. `base` is the sandboxed Claude engine the caller
    built before `swap` (allowed_tools set, empty MCP file, empty cwd) and stays as it is. Every
    other link is stripped or DROPPED:

    - API engines: the `no_tools` flag means the hub is never asked for tools.
    - Codex: `claude_cli.codex_text_only` removes the `-p` profile (home of the hub entry), sets
      `mcp_servers={}`, turns off its shell, web and file tools and uses a read-only sandbox.
      Wiping only the MCP used to leave a judge turn on Codex with a shell.
    - Grok: its MCP file sits in the working directory (the empty sandbox folder), so the hub entry
      is removed there.
    - Antigravity (`agy`) and anything unknown: dropped. `agy` reads MCP servers from a shared HOME
      file that also serves the owner's chats, so the hub cannot be removed for one turn.

    With nothing left `base` is used (a dead Claude login then fails the turn, which the judge reads
    as silence). The result goes through `_chain_of`, so a lone link on a card paused after a lock
    (plan_ban) stays refused instead of reaching the locked account once per group message."""
    try:
        candidates = list(engine._all()) if isinstance(engine, _FallbackChain) else [engine]
    except Exception:  # noqa: BLE001 - not even listable: the sandboxed base is the safe answer
        return base
    kept = []
    for link in candidates:
        if link is base:
            kept.append(link)
            continue
        try:
            stripped = _make_text_only(link)
        except Exception as exc:  # noqa: BLE001 - cannot prove it has no tools: drop it
            print(
                f'[aux strip_tools] dropped {type(link).__name__}: {type(exc).__name__}: {exc}',
                file=sys.stderr,
            )
            continue
        if stripped:
            kept.append(link)
        else:
            print(
                f'[aux strip_tools] dropped {type(link).__name__}: its tools cannot be switched off for one turn',
                file=sys.stderr,
            )
    return _chain_of(kept or [base])


# Background effort for a Claude Code link. xhigh and ultra become "high" because an older `claude`
# rejects the top two values and a background job is never worth a failed run; "off" sends nothing
# (spec 2.3.4).
_CLAUDE_EFFORT = {
    'low': 'low',
    'medium': 'medium',
    'high': 'high',
    'xhigh': 'high',
    'ultra': 'high',
}


def _cli_effort(level: str | None) -> str | None:
    return _CLAUDE_EFFORT.get(level or '')


def _plan_accounts_for(provider: str, settings: dict | None) -> list:
    """Usable accounts of a plan card holding more than one (plan_accounts); [] = run as before."""
    try:
        import plan_accounts

        current = _settings_or_read(settings)
        model_cfg = current.get('model', {}) or {}
        if provider == CLAUDE:
            import claude_auth

            if claude_auth.che_do(current) == claude_auth.API_KEY:
                return []  # Claude on an API key has no plan account to rotate
        if not plan_accounts.supported(provider) or not plan_accounts.has_extra(
            model_cfg, provider
        ):
            return []  # e.g. Antigravity off Linux: one login per machine, nothing to rotate
        # When none is usable the first switched-on account still runs (and reports its quota);
        # a switched-off one never does.
        spare = plan_accounts.fallback(model_cfg, provider)
        return plan_accounts.usable(model_cfg, provider) or ([spare] if spare else [])
    except Exception as exc:  # noqa: BLE001 - account rotation is never worth losing the step
        print(f'[aux] accounts of {provider}: {type(exc).__name__}: {exc}', file=sys.stderr)
        return []


def _per_account(provider: str, first, settings: dict | None, more) -> list:
    """One link per usable account: `first` gets the first account, `more()` builds each further link."""
    accounts = _plan_accounts_for(provider, settings)
    if not accounts:
        return [first]
    import plan_accounts

    links = [plan_accounts.use(first, provider, accounts[0]['id'])]
    links.extend(plan_accounts.use(more(), provider, account['id']) for account in accounts[1:])
    return links


def _claude_links(cli, model: str, level: str, settings: dict | None, claude_used: list) -> list:
    """Claude Code links for one step. The first one IS the caller's engine, which carries the
    allowlist, MCP and sandbox decisions (resonance and strip_tools recognise it by identity); any
    later Claude step or account is a shallow copy."""
    import copy

    link = copy.copy(cli) if claude_used else cli
    claude_used.append(link)
    link.model = model or None
    effort = _cli_effort(level)
    if effort and hasattr(link, 'effort'):
        link.effort = effort

    def another():
        twin = copy.copy(link)
        claude_used.append(twin)
        return twin

    return _per_account(CLAUDE, link, settings, another)


# Providers whose card holds exactly one endpoint, never a list of keys.
_SINGLE_ENDPOINT = ('openai-compat', 'anthropic-compat', 'ollama-local', 'muse')


def _links_for_step(
    step: dict,
    cli,
    mode: str | None,
    tag: str | None,
    codex_profile,
    settings: dict | None,
    claude_used: list,
) -> list:
    """Engines for one step of the background order. An API card gives one link per usable key, a
    plan card one link per usable account, a step this machine cannot run gives none."""
    provider = step.get('provider') or CLAUDE
    target = {'provider': provider, 'model': step.get('model') or ''}
    step_level = step.get('reasoning') or 'off'
    if provider == CLAUDE:
        return _claude_links(cli, target['model'], step_level, settings, claude_used)
    usable, reason = availability(target, settings)
    if not usable:
        print(f'[aux] {reason} -> step {provider} skipped.', file=sys.stderr)
        return []
    plan_builders = {
        CODEX: lambda: _build_codex(target, cli, mode, tag, codex_profile),
        GROK_CLI: lambda: _build_grok(target, cli, mode, tag),
        # Each extra Google account runs under its own HOME (plan_accounts.use sets agy_home); off
        # Linux the card has no extra account and this stays one link on the machine's login.
        ANTIGRAVITY: lambda: _build_antigravity(target, cli, mode, tag),
    }
    try:
        build = plan_builders.get(provider)
        if build is not None:
            return _apply_link_effort(
                _per_account(provider, build(), settings, build), provider, step_level
            )
        if provider in API_PROVIDERS:
            model_cfg = _model_section(settings)
            if provider in _SINGLE_ENDPOINT:
                accounts = []
            else:
                accounts = model_routing.usable_accounts(
                    model_cfg, provider, _KEY_FIELD.get(provider, '')
                )
            depth = step_level if step_level in model_routing.LEVELS else 'off'

            def api(key='', account=''):
                return _api_link(cli, provider, target['model'], mode, tag, depth, key, account)

            if not accounts:
                return [api()]
            return [api(account['key'], account['id']) for account in accounts]
    except Exception as exc:  # noqa: BLE001 - one broken step must not cost the others
        print(
            f'[aux router] cannot build step {provider}: {type(exc).__name__}: {exc}',
            file=sys.stderr,
        )
    return []


def _chain_of(members: list):
    """What background work runs: a single link as itself, several as a `_FallbackChain`.

    A lone link on a plan card paused after a lock (plan_ban) is still wrapped, so the chain refuses
    it here rather than calling the provider: a 5-minute loop on an Antigravity-only machine would
    otherwise ask the locked Google account 288 times a day while the owner appeals."""
    if len(members) != 1:
        return _FallbackChain(members)
    lone = members[0]
    if plan_ban.paused(_FallbackChain._provider_model(lone)[0]):
        return _FallbackChain(members)
    return lone


def _first_step(sp: dict, spec, model_cfg: dict) -> dict:
    asked = sp.get('reasoning')
    if asked in model_routing.LEVELS:
        depth = asked
    elif spec is None:
        depth = model_routing.background_spec(model_cfg)['reasoning']
    else:
        depth = 'off'
    return {
        'provider': sp.get('provider') or CLAUDE,
        'model': sp.get('model') or '',
        'reasoning': depth,
    }


def _card_order(model_cfg: dict, s: dict):
    """The card order to walk, or None to let model_routing use the saved one as is."""
    saved = model_routing.stored_order(model_cfg)
    if not saved:
        # Settings never migrated have no saved order: MAIN plus every API card holding a key,
        # which is exactly what the migration will store.
        head = [model_routing.main_provider(model_cfg)]
        return head + [p for p in API_PROVIDERS if api_key_for(p, s)]
    if CONNECTED_IDS is None:
        return None
    # A card signed in after the order was saved (Antigravity signs in from a terminal) joins at the
    # end, as the Models page draws it. Before, with Claude Code and ChatGPT both signed out, jobs
    # never reached a signed-in Antigravity. Every card of the saved order stays.
    try:
        late = [p for p in (CONNECTED_IDS(s) or []) if p not in saved]
    except Exception as exc:  # noqa: BLE001 - the saved order still runs
        print(f'[aux router] signed-in cards: {type(exc).__name__}: {exc}', file=sys.stderr)
        late = []
    return saved + late if late else None


def swap(
    cli,
    mode: str = None,
    tag: str = None,
    spec: dict = None,
    codex_profile=None,
    settings: dict = None,
):
    """Claude engine already built -> the background ROUTER (model-routing-spec part 2.4).

    Order: the background model (or `spec`, e.g. an assistant's own model), then the usage order of
    the Models page from the top (MAIN, fallback 1, 2, ...), each card at its own model and effort;
    MAIN used to come last. An API card adds one link per usable key. The chain is the same at
    every level: a link that already called a tool and then broke stops the chain
    (_FallbackChain), so nothing is sent twice. The chain used to be fixed (Claude, the main brain,
    OpenRouter free) and `full` jobs had none.

    A broken config still keeps background work alive: with no buildable link at all the caller's
    Claude engine comes back."""
    try:
        current = _settings_or_read(settings)
        model_cfg = current.get('model', {}) or {}
        sp = spec if spec is not None else read_spec(current, tag=tag)
        first = _first_step(sp, spec, model_cfg)
        order = _card_order(model_cfg, current)
        links, claude_used = [], []
        # A plan's quota belongs to the account, not the model: a second Claude step after Claude ran
        # dry would only cost another failed call, so each plan provider appears once.
        for step in model_routing.background_chain(
            model_cfg, order, first=first, once=_PLAN_PROVIDERS
        ):
            links.extend(_links_for_step(step, cli, mode, tag, codex_profile, current, claude_used))
        # Automatic background model on a plan: the pick came from the provider's list and the plan
        # appears only once above. If the provider refuses it (not in the plan, withdrawn) the job
        # must still run, so one last link uses MAIN's own model, as before Automatic.
        if (
            spec is None
            and first['provider'] in _PLAN_PROVIDERS
            and model_routing.background_auto(model_cfg)
        ):
            main_model = model_routing.profile(model_cfg, first['provider'])['model']
            if (main_model or '') != (first['model'] or ''):
                last_step = {
                    'provider': first['provider'],
                    'model': main_model,
                    'reasoning': first['reasoning'],
                    'step': 'main',
                }
                links.extend(
                    _links_for_step(last_step, cli, mode, tag, codex_profile, current, claude_used)
                )
        return _chain_of(links) if links else cli
    except Exception as exc:
        print(f'[aux swap] {exc} -> keeping the Claude engine.', file=sys.stderr)
    return cli
