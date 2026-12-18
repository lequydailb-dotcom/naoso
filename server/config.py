"""Where NAOTA keeps its own configuration: server/settings.json (gitignored, holds secrets).

Covers the workspace, the owner account (salted password hash, 2FA), the model engines, the
channels and the context-saving rollouts, plus the sign-in sessions and API tokens kept beside
it. Login is only enforced once a password exists, so a fresh local install runs open.
"""

import contextlib
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
from pathlib import Path

import kept

# Everything Naota writes for itself lives under NAOTA_STATE_DIR. Unset means the server/ folder
# (old machines keep working); Docker and VPS installs point it at a writable volume because the
# code tree inside the container is read-only.
STATE_DIR = Path(os.getenv('NAOTA_STATE_DIR', str(Path(__file__).parent)))
with contextlib.suppress(Exception):
    STATE_DIR.mkdir(parents=True, exist_ok=True)

SETTINGS_PATH = STATE_DIR / 'settings.json'
# Uploaded logo and avatar. Lives in state (not dashboard/) so it is writable and survives updates.
BRANDING_DIR = STATE_DIR / 'branding'


def _rollout(policy: str, **extra) -> dict:
    """One context-runtime rollout block. Every one ships at 0 basis points, salted with its policy name."""
    return {'policy_version': policy, 'allocation_basis_points': 0, 'salt': policy, **extra}


# Catalog of Claude model ids shared by the CLI list (after its aliases) and the Anthropic API list.
_CLAUDE_IDS = [
    'claude-fable-5-2',
    'claude-opus-5-5',
    'claude-sonnet-5-5',
    'claude-haiku-5-5',
    'claude-fable-5-1',
    'claude-opus-5',
    'claude-sonnet-5',
    'claude-opus-4-8',
    'claude-sonnet-4-6',
    'claude-haiku-4-5',
]
_EVERY_CHANNEL = ['dashboard', 'telegram', 'cli']
_EVERY_BRAIN_KIND = ['api', 'cli', 'oauth']

_DEFAULT = {
    'workspace_name': 'NAOTA',
    'setup_done': False,  # first-run wizard finished
    # Owner account. `totp` is 2FA: off (or no secret) leaves the login gate as it always was.
    # `recovery` stores only hashed one-time codes, shown once when made. `last_step` is the TOTP
    # step used last, so a still-valid code cannot be replayed.
    'auth': {
        'username': '',
        'password_hash': '',
        'salt': '',
        'totp': {'enabled': False, 'secret': '', 'recovery': [], 'last_step': 0},
    },
    # Custom logo shown in the header, sidebar and login screen. Empty extension = built-in image.
    'branding': {'logo_ext': '', 'logo_v': 0},
    # Own domain for automatic HTTPS; Caddy asks /tls-check before requesting a certificate.
    'domain': {'custom': ''},
    # Three separate knobs on purpose: screen language, reply language and money/time locale.
    # ui_lang '' means nobody picked yet; the dashboard guesses from the browser and saves it.
    # reply_lang is always 'auto' since 2026-11-15 (Naota answers in the writer's language); it
    # stays for the improvement trials, and an older pin is moved into the profile at startup
    # (main.migrate_reply_lang_to_profile). tz and currency are not tied to the language.
    'locale': {
        'ui_lang': '',
        'reply_lang': 'auto',
        'tz': 'Asia/Ho_Chi_Minh',
        'currency': 'VND',
    },
    # Speech. tts_provider: edge (free, fallback) | openai (uses model.openai_api_key) | elevenlabs.
    'voice': {
        'tts_provider': 'edge',
        'openai_tts_voice': 'alloy',  # alloy, echo, fable, onyx, nova, shimmer, ash, sage, coral
        'openai_tts_model': 'gpt-4o-mini-tts',  # or tts-1 / tts-1-hd
        'elevenlabs_key': '',
        'elevenlabs_voice': '21m00Tcm4TlvDq8ikWAM',  # Rachel, a multilingual premade voice
        'elevenlabs_model': 'eleven_flash_v2_5',  # handles Vietnamese; multilingual_v2 does not
        # Voice call lane: standard | fast | live. Fast is the default; with no voice brain set
        # a mic message still goes to the main brain, so old settings behave as before.
        'mode': 'fast',
        'brain_provider': '',  # '' = main brain, or antigravity | groq | gemini | openai | openrouter
        'brain_model': '',  # '' = the provider's own default
        # Legacy key, superseded by `voice.ear` (auto | groq | off). `ear` deliberately has no
        # default here: a missing key reads as auto, while a saved stt_provider of groq still
        # counts as a Groq choice in voice_ear.setting.
        'stt_provider': 'browser',  # browser (Web Speech) | groq (Whisper via model.groq_api_key)
        'stt_model': '',  # '' = newest Whisper Groq offers; a name pins that model
        'live_provider': 'gemini',  # gemini | openai, both need an API key on the Models page
        'live_model': '',  # '' = suggestion from voice_live.PROVIDERS
        'live_voice': '',
        'live_proactive': True,  # Live over API ignores speech not aimed at Naota
        'live_turn': 'normal',  # fast | normal | slow reply pacing for Live over API
    },
    'model': {
        # Main model by provider. Empty = derived from the legacy `engine` fields below.
        'main': {'provider': '', 'model': ''},
        # Model for background work (loops, metrics, ingest). '' = default; a cheap alias saves money.
        'auxiliary': {'model': ''},
        # Telegram's own model. Empty provider follows the main model; setting one pins it, so
        # trying models on the web no longer drags the family phone along, and /model on
        # Telegram edits this slot instead of the main one.
        'telegram': {'provider': '', 'model': ''},
        # Money figures only the owner can tell (providers expose no plan price or plan quota).
        # 0 means "not stated", and the Usage page must say so rather than guess.
        # gia_goi_thang_usd: monthly plan fee. ngan_sach_thang_usd: monthly cash cap for API keys.
        # tu_phanh: on hitting the cap, move background work to a free route (aux_engine); off by
        # default since switching models behind the owner's back needs consent.
        # tran_5h: token quota of one 5-hour window, when the owner knows it.
        'gia_goi_thang_usd': 0,
        'ngan_sach_thang_usd': 0,
        'tu_phanh': False,
        'tran_5h': 0,
        # Weekly token report (Monday 8am). '' = off, 'auto' = default channel, or a target such
        # as 'web:<sid>', a Telegram chat_id or 'zalo:<id>'.
        'bao_cao_tuan': '',
        # Thinking depth for chat: off | low | medium | high, mapped per engine. 'high' matches
        # model_routing.DEFAULT_LEVEL; 'off' answered badly for people who never opened it.
        'reasoning': 'high',
        'fast': False,  # composer bolt: quicker, costs more
        # How the Claude Code card signs in: 'subscription' leaves login to the `claude` binary
        # (Naota never reads that token); 'api_key' hands anthropic_api_key to the binary through
        # the environment, the route Anthropic names for third-party products
        # (claude_auth.CANH_BAO_SUBSCRIPTION). Either way the CLI keeps every capability.
        'claude_auth': 'subscription',
        # 'token' mode: a one-year token from `claude setup-token`, passed as
        # CLAUDE_CODE_OAUTH_TOKEN (claude_auth.py). Stored encrypted; `_at` records when.
        'claude_oauth_token': '',
        'claude_oauth_token_at': 0,
        # Daily `claude update` (claude_update.py); NAOTA_CLAUDE_AUTO_UPDATE=0 still wins.
        'claude_auto_update': True,
        'openrouter_key': '',
        'anthropic_api_key': '',
        'openai_api_key': '',
        'gemini_api_key': '',  # OpenAI-compatible endpoint
        'groq_api_key': '',  # OpenAI-compatible endpoint
        'deepseek_api_key': '',  # OpenAI-compatible endpoint
        # 'ollama' is Ollama Cloud. A home Ollama needs an address of its own (see ollama_local_*),
        # since on a VPS "localhost" is the container, not the owner's computer.
        'ollama_key': '',
        # 'openai-compat': any Chat Completions endpoint (LiteLLM, vLLM, a proxy). The base runs
        # up to /v1; Naota appends /chat/completions and /models. The key may stay empty.
        'openai_compat_base': '',
        'openai_compat_key': '',
        # 'anthropic-compat': one gateway speaking the Messages API. The base is shaped like
        # Claude Code's ANTHROPIC_BASE_URL (no /v1); Naota appends /v1/messages.
        'anthropic_compat_base': '',
        'anthropic_compat_key': '',
        # 'muse' through Muse Gateway (server/muse.py). Accounts live in the gateway; here only
        # the on switch and, for a remote gateway, its address and admin key (empty = local).
        'muse_on': False,
        'muse_base': '',
        'muse_key': '',
        # 'ollama-local': an Ollama the owner points at by address, this machine or another one
        # at home, which is also how a Docker or VPS install reaches it.
        'ollama_local_endpoint': '',  # e.g. http://127.0.0.1:11434 or http://192.168.1.20:11434
        'ollama_local_key': '',  # only behind a reverse proxy that wants auth
        # Hardware of that machine, for model suggestions. source: auto (read locally, native
        # install with a localhost endpoint) | manual (owner typed it) | unknown (play safe).
        'ollama_local_specs': {'source': 'unknown', 'ram_gb': 0, 'has_gpu': False, 'vram_gb': 0},
        # 'openai-oauth': ChatGPT Plus/Pro signed in by device code (openai_oauth.py).
        'openai_oauth': {
            'access_token': '',
            'refresh_token': '',
            'id_token': '',
            'account_id': '',
            'plan': '',
            'expires_at': 0,
        },
        # Legacy fields, kept in step with `main` for older code paths.
        'engine': 'cli',  # cli | openrouter | anthropic-api
        'claude_model': '',  # '' = CLI default, or opus/sonnet/haiku/fable
        'openrouter_model': 'openai/gpt-4o-mini',
        # Model lists per provider (Telegram /model reads 'claude' and 'openrouter').
        'catalog': {
            # The fallback list that works without any key. /provider/models fetches the real
            # list and stores it; stored lists are unioned with this one (provider_models_index)
            # rather than replacing it. Aliases come first since they track the newest model;
            # the full ids let `_claude_api_model` translate an alias.
            'claude': ['fable', 'opus', 'sonnet', 'haiku', *_CLAUDE_IDS],
            'anthropic-api': list(_CLAUDE_IDS),
            'openai': ['gpt-4o', 'gpt-4o-mini', 'o3-mini'],
            'gemini': ['gemini-2.5-flash', 'gemini-2.5-pro', 'gemini-2.0-flash'],
            'groq': ['openai/gpt-oss-120b', 'qwen3-32b'],
            'deepseek': ['deepseek-flash', 'deepseek-v4-pro'],
            'muse': ['muse-1'],  # the gateway serves a single model
            # These three are asked live (codex app-server model/list, `agy models`, the Grok
            # CLI) and the last good answer is remembered, so nothing is pinned here.
            'openai-oauth': [],
            'antigravity-cli': [],
            'grok-cli': [],
            'openrouter': [
                'openai/gpt-4o-mini',
                'anthropic/claude-3.5-sonnet',
                'google/gemini-2.0-flash-001',
                'deepseek/deepseek-chat',
            ],
        },
    },
    # naota_generate_image. strip_c2pa removes the provider's "made by AI" Content Credentials.
    # Off by default: keeping the mark is the safe state, and turning it on is the owner's own
    # call, along with disclosing AI content wherever they publish it.
    'image': {'strip_c2pa': False},
    # Pack store: a public JSON index; empty url = Naota's own store (see pack-store-index).
    'packs': {'store_url': '', 'tokens': {}},
    # Media cache of the brain (attachments/, inbox/). Pictures are raw material: once read into
    # notes they expire instead of filling the VPS disk. Values <= 0 turn a rule off, enabled
    # False turns cleaning off. staging_days covers STATE_DIR/.staging, where files pasted into
    # the chat box land for a single turn.
    'media': {'enabled': True, 'max_age_days': 30, 'max_mb': 300, 'staging_days': 3},
    'telegram': {'enabled': False, 'token': '', 'chat_id': ''},
    # The owner's Zalo bot (official bot API), shaped like telegram on purpose. chat_id is the
    # allow-list and on Zalo it is a hex string; nobody can look it up, so a stranger messaging
    # the bot gets queued with a pairing code the owner approves (`_ZALO_CHO` in main.py).
    'zalo_bot': {'enabled': False, 'token': '', 'chat_id': ''},
    # Owner channels on Slack (Socket Mode) and WhatsApp (Cloud API). `allow` lists Slack user
    # ids or phone numbers; empty lets nobody in and strangers get a pairing code
    # (server/owner_channels.py). `verify_token` is the generated webhook handshake, not a secret.
    'slack': {'enabled': False, 'bot_token': '', 'app_token': '', 'allow': ''},
    'whatsapp': {
        'enabled': False,
        'phone_number_id': '',
        'access_token': '',
        'app_secret': '',
        'allow': '',
        'verify_token': '',
    },
    # Messenger serves customer bots only (their credentials live in the channel-account store);
    # this keeps the generated handshake string Meta echoes back.
    'messenger': {'verify_token': ''},
    # Zalo OA, customer bots only: domain verification codes, served as /zalo_verifier<code>.html.
    'zalo_oa': {'site_codes': []},
    # WeChat Official Account, customer bots only: the server-config Token every webhook
    # signature is checked against. Generated once and kept encrypted.
    'wechat': {'webhook_token': ''},
    # Discord (Gateway bot) and Lark/Feishu (long connection). `allow` works as on Slack, empty =
    # nobody. Lark `domain`: 'lark' (open.larksuite.com) or 'feishu' (open.feishu.cn).
    'discord': {'enabled': False, 'bot_token': '', 'allow': ''},
    'lark': {'enabled': False, 'app_id': '', 'app_secret': '', 'domain': 'lark', 'allow': ''},
    # Brain backup to a private GitHub repo. token is a fine-grained PAT (Contents) and never
    # reaches the brain repo. sync_images is off because git keeps pictures forever; with it on,
    # turn it on for every machine sharing the repo (git_brain._sync_mirror guards cross deletes)
    # and media cleaning skips attachments/. use_github reuses the Connections page link
    # (backup_github.py).
    'backup': {
        'enabled': False,
        'repo_url': '',
        'token': '',
        'branch': 'main',
        'use_github': False,
        'interval_hours': 6,
        'sync_images': False,
        'last_backup': 0.0,
        'last_status': '',
    },
    'dashboard': {
        # False opens straight into the Console with no graph (light for VPS and phones); narrow
        # screens get lite mode regardless.
        'graph_enabled': True,
        # Re-run a question once a subscription limit lifts; toggled from the limit card in chat.
        'auto_resume': True,
    },
    # MCP managed by Naota (mcp_servers.json). strict: only Naota's connections
    # (--strict-mcp-config). hub: every engine goes through the single "naota" hub entry; false
    # returns to one entry per server. lazy_tools: 'auto' switches to the two meta tools
    # (naota_search_tools / naota_run_tool) once the tool count passes lazy_threshold or the
    # exposed schemas pass lazy_char_budget characters; True/False forces it. lazy_top_k is the
    # number of search hits. ambient_hint lists connectors attached to the Claude account too.
    'mcp': {
        'strict': False,
        'hub': True,
        'lazy_tools': 'auto',
        'lazy_threshold': 40,
        'lazy_top_k': 8,
        'lazy_char_budget': 6000,
        'ambient_hint': True,
    },
    # Adaptive context runtime. Every rollout ships at 0 basis points and the mode stays
    # 'shadow', so dispatch is unchanged until someone sets mode 'canary', a positive allocation
    # and real quotas.
    'context_runtime': {
        'mode': 'shadow',
        'retention_days': 14,
        'export_enabled': False,
        'estimate_chars_per_token': 3.0,  # rough, reconciled against real usage
        # Who picked the saving level. Empty source means nobody did, so the shipped level may
        # still be raised (`_ap_muc_mac_dinh`); 'user' means hands off.
        'preset_choice': {'level': '', 'source': '', 'at': ''},
        # Fast path. Telegram and CLI are listed too: with only the dashboard, a saving level
        # switched on did nothing for the channel people use most. All three brain kinds can
        # call directly; a broken token makes that turn fall back to the normal route.
        'canary': _rollout(
            'fast-path-canary-v1',  # allocation: 100 basis points = 1%, stable per session
            channels=list(_EVERY_CHANNEL),
            provider_kinds=['api', 'oauth', 'cli'],
            registry_max_age_seconds=900,
            estimator_safety_factor=1.35,
            max_objective_chars=12000,
            # Minimum resolver SCORE for "this may need a tool". Counting raw word hits would
            # never let the fast path run once hundreds of MCP tools are attached. Lower = more
            # shortcuts but more misses. Same scale as readonly_canary.min_resolver_score.
            min_resolver_score=0.45,
            # No commercial quotas are guessed. Operators add versioned rules such as
            # {"id": "groq-free", "provider": "groq", "model_pattern": "llama-*",
            #  "rolling_tpm": 12000, "context_window": 131072,
            #  "reserved_output_tokens": 1200, "window_seconds": 60}
            quota_profiles=[],
        ),
        # One read-only capability: a round to build arguments and a round to answer. Only
        # capabilities matching capability_profiles may run; an empty list runs nothing.
        'readonly_canary': _rollout(
            'readonly-single-step-v1',
            channels=['dashboard'],
            provider_kinds=['api'],
            registry_max_age_seconds=900,
            min_resolver_score=0.45,
            estimator_safety_factor=1.35,
            quota_profiles=[],  # empty = the fast-path quotas above
            # Allowlist entries carry id, source_type, name_pattern, timeout_seconds,
            # excerpt_chars, lease_ttl_seconds, max_artifact_bytes, retention_seconds.
            capability_profiles=[],
        ),
        # Small planner manifest, exact schema per step, then an evidence bundle. Its quota
        # rules need real input/output prices (input_cost_per_million, output_cost_per_million)
        # so the money budget can fail closed; prices are never guessed from a provider name.
        'orchestrator_canary': _rollout(
            'readonly-orchestrator-v1',
            channels=['dashboard'],
            provider_kinds=['api'],
            registry_max_age_seconds=900,
            min_resolver_score=0.32,
            estimator_safety_factor=1.35,
            max_candidate_manifests=8,
            max_cycles=2,
            max_total_steps=6,
            max_parallel=3,
            max_model_rounds=10,
            max_evidence=8,
            max_task_input_tokens=20000,
            max_task_output_tokens=6000,
            max_cost_usd=0.05,
            deadline_seconds=90,
            # A task resumed after a restart gets a fresh deadline, a bounded number of times.
            max_deadline_extensions=2,
            planner_output_tokens=600,
            argument_output_tokens=500,
            min_information_gain=0.20,
            per_evidence_excerpt_chars=2500,
            failure_repeat_limit=2,
            quota_profiles=[],
            capability_profiles=[],  # empty runs nothing; each group may cap args, TTL, timeout
        ),
        # Workflows on a checkpointed graph. No slugs = nothing runs. Writing nodes always stop
        # to ask; the flag only decides whether such a workflow may reach that question at all.
        'workflow_canary': _rollout(
            'workflow-graph-canary-v1',
            allowed_slugs=[],
            max_nodes=24,
            max_parallel=3,
            node_timeout_seconds=300,
            max_nesting_depth=1,
            allow_write_nodes=False,
        ),
        # Agents: workflows allowed to replan. Permissions are pinned from the first graph and
        # never widen on a replan. No slugs = nothing runs.
        'agent_canary': _rollout(
            'agent-replan-canary-v1',
            allowed_slugs=[],
            max_replan_rounds=2,
            max_total_nodes=24,
            max_nodes_per_replan=3,
            failure_repeat_limit=2,
        ),
        # Per-step model choice: capabilities filter first, price ranks after, so a cheaper
        # model never wins without a required capability. A rule without `supports` has none.
        # No models = keep the owner's choice. Rule shape: {"id", "provider", "model",
        # "supports": ["tools"], "context_window", "input_cost_per_million",
        # "output_cost_per_million", "latency_hint_ms", "reliability", "data_classes"}.
        'model_router_canary': _rollout(
            'model-router-canary-v1',
            step_kinds=['model_step'],
            allow_downgrade_on_risk=False,
            models=[],
        ),
        # Operator-declared hard quotas for context sources; empty = the fast-path ones.
        'context_sources': {'quota_profiles': []},
        # Context ceiling for subscription engines (Claude Code, ChatGPT/Codex). Plans publish
        # no per-minute quota, so demanding one would force invented numbers and send every
        # turn down the old route. This is only a budget for picking sources, never a reason to
        # refuse a turn (AdaptiveContextCanary._quota, the subscription_soft branch). 180k sits
        # safely under the 200k window of current Claude models.
        'subscription_context': {
            'context_window': 180000,
            'reserved_output_tokens': 8000,
        },
        # Default ceiling for API-key engines when nothing better is known. Without it only
        # Groq had limits (model_limits.KNOWN_LIMITS), and a saving level turned on for
        # OpenRouter, OpenAI, Gemini or Anthropic quietly kept sending everything. It is a
        # compile budget, not a claim about anyone's TPM: going over falls back softly, and a
        # real limit reported by the provider (limit_learner) takes priority next turn. 32k fits
        # nearly every API model and still dwarfs a typical capsule of about 1,000 tokens.
        'api_context': {
            'context_window': 32000,
            'reserved_output_tokens': 4000,
        },
        # Budget from limits Naota learned out of provider refusals (limit_learner), so savings
        # keep working right when quotas bite instead of waiting for someone to type them in.
        # safety_factor leaves room because per-minute windows slide and token counts are rough.
        'learned_quota': {
            'enabled': True,
            'reserved_output_tokens': 1200,
            'safety_factor': 0.85,
        },
        # Three independent rollouts; a source that fails or lacks confidence alone falls back.
        # conversation_state is API-only on purpose: Claude Code and Codex resume their own
        # threads, so adding a transcript there would send the history twice.
        'conversation_state_canary': _rollout(
            'conversation-state-v1',
            channels=['dashboard'],
            provider_kinds=['api'],
            recent_messages=6,
        ),
        'memory_canary': _rollout(
            'sourced-memory-v1',
            channels=list(_EVERY_CHANNEL),
            provider_kinds=list(_EVERY_BRAIN_KIND),
            max_items=6,
            min_confidence=0.38,
        ),
        'lazy_skill_canary': _rollout(
            'lazy-skill-v1',
            channels=list(_EVERY_CHANNEL),
            provider_kinds=list(_EVERY_BRAIN_KIND),
            max_body_chars=12000,
        ),
        # Write tools, enabled per capability group only. Three closed doors: allocation 0, no
        # groups, and every write needs the owner to type a confirmation code. A group looks
        # like {"id": "calendar-create", "source_type": "mcp", "source_id_pattern":
        # "google-calendar", "name_pattern": "*create_event*", "timeout_seconds": 30,
        # "lease_ttl_seconds": 300, "resource_lock_fields": ["calendar_id", "start"],
        # "reconcile_capability_id": ..., "reconcile_arguments": {...},
        # "reconcile_success_marker": ...}. Without a reconcile route a group stays legacy
        # unless the operator sets "allow_unreconcilable": true.
        'write_canary': _rollout(
            'write-single-step-v1',
            channels=['dashboard'],
            provider_kinds=['api'],
            registry_max_age_seconds=900,
            min_resolver_score=0.55,
            estimator_safety_factor=1.35,
            confirmation_ttl_seconds=900,
            quota_profiles=[],
            capability_profiles=[],
        ),
    },
}


# Fields encrypted at rest (Fernet via secrets_store, as MCP secrets are). A plaintext value from
# an older file still reads as is and gets wrapped as "enc:" on the next save. Losing .secret_key
# makes these read as "" (type the key again), which beats leaving keys readable.
# A trailing ".*" covers every key of that dict, for stores whose keys are chosen by the user or
# generated (see `_secret_keys`).
_SECRET_PATHS = (
    'packs.tokens.*',  # one access token per private pack host
    'model.openrouter_key',
    'model.anthropic_api_key',
    'model.openai_api_key',
    'model.gemini_api_key',
    'model.groq_api_key',
    'model.deepseek_api_key',
    'model.ollama_key',
    'model.ollama_local_key',
    'model.openai_compat_key',
    'model.anthropic_compat_key',
    'model.muse_key',
    'model.claude_oauth_token',  # runs the owner's Claude plan for a year
    'model.account_keys.*',  # per-account keys of provider cards (model_routing)
    'model.openai_oauth.access_token',
    'model.openai_oauth.refresh_token',
    'model.openai_oauth.id_token',
    'telegram.token',
    'zalo_bot.token',
    'backup.token',
    'voice.elevenlabs_key',
    'slack.bot_token',
    'slack.app_token',
    'whatsapp.access_token',
    'whatsapp.app_secret',
    'discord.bot_token',
    'lark.app_secret',
    'wechat.webhook_token',
    # The TOTP secret mints login codes, so it is as sensitive as the password itself.
    'auth.totp.secret',
    'remote_tunnel.token',  # Cloudflare Tunnel: serves anything on the owner's hostname
    'github.token',  # GitHub in chat: pushes and merges on the owner's repos
    'github.refresh_token',
)


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


def _log_security_event(event: str, **fields) -> None:
    """Best-effort entry in the security log; a failure there never stops the caller."""
    with contextlib.suppress(Exception):
        import security_log

        security_log.record(event, **fields)


def _secret_keys(cfg, path):
    """(container dict, key) pairs a `_SECRET_PATHS` entry points at; a final '*' yields every key."""
    *branch, leaf = path.split('.')
    holder = cfg
    for step in branch:
        child = holder.get(step) if isinstance(holder, dict) else None
        if not isinstance(child, dict):
            return []
        holder = child
    if not isinstance(holder, dict):
        return []
    if leaf != '*':
        return [(holder, leaf)]
    return [(holder, name) for name in list(holder)]


def _apply_to_secrets(cfg, convert):
    """Run `convert` (encrypt or decrypt) in place over every non-empty secret string."""
    for dotted in _SECRET_PATHS:
        for holder, name in _secret_keys(cfg, dotted):
            value = holder.get(name)
            if isinstance(value, str) and value:
                holder[name] = convert(value)
    return cfg


# Parsed settings cached by the file's (mtime_ns, size). The auth and CSRF guards call
# read_settings on every request, and a fresh read plus Fernet decrypt costs several ms each time.
# Any write changes the signature, so the next call reads again. Callers get their own copy.
_SETTINGS_CACHE = {'sig': None, 'cfg': None}


def _settings_sig_now():
    try:
        info = SETTINGS_PATH.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


# The signature itself is held in memory (kept.py) so a stalling disk cannot freeze the event
# loop on every request (2026-11-13). Saves through Naota drop it at once; a hand edit of the
# file is noticed about a second later.
_SETTINGS_SIG = kept.Value(
    lambda: _settings_sig_now(), key=lambda: str(SETTINGS_PATH), name='settings.json'
)

# Serialises every read-modify-write of settings.json so two threads cannot each save over the
# other's change. Re-entrant because update_settings calls write_settings while holding it.
_SETTINGS_LOCK = threading.RLock()


def _bak_path() -> Path:
    """Last good copy before the latest save. Computed per call because tests move SETTINGS_PATH."""
    return SETTINGS_PATH.with_name(SETTINGS_PATH.name + '.bak')


class SettingsUnreadable(RuntimeError):
    """settings.json exists but neither it nor its `.bak` can be read. Raised instead of handing
    back defaults, because defaults look like a new install and the next save would overwrite the
    real file with them."""


# Windows often blocks a file for a few dozen ms right after it is written (antivirus, sync
# tools, our own os.replace), so a read is retried before the file is called broken.
_READ_ATTEMPTS = 6

# True when the latest read had to fall back to `.bak`. Such a result is not cached, so the next
# read tries the real file again.
_LAST_READ_FROM_BACKUP = [False]


def _keep_broken_copy(failure) -> Path:
    """Save the unreadable bytes beside the file (once per distinct content) and return that path."""
    target = SETTINGS_PATH.with_name(SETTINGS_PATH.name + '.bad')
    if isinstance(failure, OSError):
        return target  # the file is locked, not damaged: nothing worth copying
    with contextlib.suppress(Exception):
        blob = SETTINGS_PATH.read_bytes()
        digest = hashlib.sha1(blob).hexdigest()[:8]
        target = SETTINGS_PATH.with_name(f'{SETTINGS_PATH.name}.bad-{digest}')
        if not target.exists():
            target.write_bytes(blob)
    return target


def _read_backup_settings():
    """The `.bak` copy as a dict, or None when it is missing, not an object or never readable."""
    for attempt in range(1, _READ_ATTEMPTS + 1):
        try:
            parsed = json.loads(_bak_path().read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        except Exception:  # noqa: BLE001
            time.sleep(0.03 * attempt)
            continue
        return parsed if isinstance(parsed, dict) else None
    return None


def _read_disk_settings() -> dict:
    """settings.json exactly as stored (no defaults merged, nothing decrypted); {} with no file.

    A damaged file is never treated as empty: the bad bytes are kept as `.bad-*`, the `.bak` copy
    is used if it reads, and when the file cannot even be opened `SettingsUnreadable` is raised,
    because returning {} would show the setup wizard and the next save would wipe the account,
    models and channels. Only a truly corrupt file with no usable `.bak` falls back to defaults,
    so the owner can set the machine up again."""
    if not SETTINGS_PATH.exists():
        return {}
    failure = None
    for attempt in range(1, _READ_ATTEMPTS + 1):
        try:
            parsed = json.loads(SETTINGS_PATH.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {}
        except Exception as exc:  # noqa: BLE001 - sorted out below
            failure = exc
        else:
            if isinstance(parsed, dict):
                return parsed
            failure = ValueError(f'settings.json không phải object JSON ({type(parsed).__name__})')
        time.sleep(0.03 * attempt)
    kept_at = _keep_broken_copy(failure)
    _warn(
        f'[config] settings.json ĐỌC HỎNG ({type(failure).__name__}: {failure}). '
        f'Đã giữ bản hỏng ở {kept_at.name}; đang dùng bản dự phòng {_bak_path().name} nếu có.'
    )
    backup = _read_backup_settings()
    if backup is not None:
        _LAST_READ_FROM_BACKUP[0] = True
        return backup
    if isinstance(failure, OSError):
        # Locked or forbidden, so the real file is still intact: calling this a new machine
        # would let the next save erase it.
        raise SettingsUnreadable(
            f'settings.json không đọc được ({type(failure).__name__}: {failure}) và không có bản '
            'dự phòng dùng được. Naota KHÔNG coi đây là máy mới để khỏi ghi đè cấu hình thật.'
        )
    return {}


def _staging_name(target: Path) -> Path:
    return target.with_name(f'.{target.name}.{os.getpid()}.{threading.get_ident()}.tmp')


def _store_backup(blob: bytes) -> None:
    """Atomically replace `.bak` with `blob`; a torn `.bak` would fail exactly when it is needed."""
    backup = _bak_path()
    staging = _staging_name(backup)
    staging.write_bytes(blob)
    try:
        os.replace(staging, backup)
    except OSError:
        with contextlib.suppress(OSError):
            staging.unlink()


def _backup_current_then_copy_mode(staging: Path) -> None:
    current = SETTINGS_PATH.read_bytes()
    if isinstance(json.loads(current.decode('utf-8')), dict):  # only a good file becomes `.bak`
        _store_backup(current)
    os.chmod(staging, SETTINGS_PATH.stat().st_mode & 0o777)


def _atomic_write_settings(text: str) -> None:
    """Write settings.json through a synced temp file and os.replace, so a crash mid-save (container
    stopped, power cut) can never leave half a file. The previous good file becomes `.bak`."""
    staging = _staging_name(SETTINGS_PATH)
    try:
        with open(staging, 'w', encoding='utf-8', newline='\n') as handle:
            handle.write(text)
            handle.flush()
            with contextlib.suppress(OSError):
                os.fsync(handle.fileno())
        if SETTINGS_PATH.exists():
            with contextlib.suppress(Exception):
                _backup_current_then_copy_mode(staging)
        # On Windows a reader holding the file can make the swap fail for a moment.
        attempt = 1
        while True:
            try:
                os.replace(staging, SETTINGS_PATH)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * attempt)
                attempt += 1
        _SETTINGS_SIG.drop()  # whichever thread reads next sees the new file
    finally:
        with contextlib.suppress(Exception):
            if staging.exists():
                staging.unlink()


def _deep_merge(base: dict, patch: dict) -> dict:
    """Merge `patch` into `base` recursively, in place, and return `base`.

    A one-level update would replace a whole nested block such as `context_runtime.canary` when
    a file sets one field of it, silently dropping its quota and capability lists, and with them
    the rollout the operator just turned on. Lists are replaced, not appended: they hold rules,
    and appending rules would duplicate them and make old ones impossible to remove.
    """
    for name, incoming in (patch or {}).items():
        existing = base.get(name)
        if isinstance(incoming, dict) and isinstance(existing, dict):
            _deep_merge(existing, incoming)
            continue
        base[name] = incoming
    return base


RUNTIME_MODES = ('off', 'observe', 'shadow', 'canary', 'on')

# Which rollouts each saving level switches on (basis points). The source of truth: main's
# RUNTIME_PRESETS only adds labels. It lives here because `_ap_muc_mac_dinh` needs it and this
# module cannot import main.
PRESET_DUONG = {
    'off': {'mode': 'shadow', 'duong': {}},
    'saving': {
        'mode': 'canary',
        'duong': {
            'conversation_state_canary': 10000,
            'memory_canary': 10000,
            'lazy_skill_canary': 10000,
        },
    },
    'max': {
        'mode': 'canary',
        'duong': {
            'conversation_state_canary': 10000,
            'memory_canary': 10000,
            'lazy_skill_canary': 10000,
            'canary': 10000,
        },
    },
}

# The level this release ships with. Changing this one value reaches every machine whose owner
# never picked a level, old installs included; editing `_DEFAULT` would not (see
# `_ap_muc_mac_dinh`). 'max' sends roughly 460 fixed tokens per turn on a sample brain against
# roughly 8,900 with saving off, and every route in it fails closed to the full prompt.
PRESET_MAC_DINH = 'max'


def _ap_muc_mac_dinh(cfg: dict) -> bool:
    """Raise the saving level to at least the shipped one, unless the owner has chosen a level.

    write_settings stores the whole merged config, so the defaults of the day a machine first
    saved anything are frozen into its file, and a later, better default would never reach it.
    A stored 0 could mean "chose Off" or "nobody chose"; the `preset_choice.source == 'user'`
    mark tells them apart, and with it nothing is touched. Only ever raises, never lowers, so a
    machine already above the default keeps its level. Returns True when something changed.
    """
    runtime = cfg.get('context_runtime')
    if not isinstance(runtime, dict):
        return False
    choice = runtime.get('preset_choice')
    if isinstance(choice, dict) and str(choice.get('source') or '') == 'user':
        return False
    shipped = PRESET_DUONG.get(PRESET_MAC_DINH) or {}
    routes = shipped.get('duong') or {}
    bumped = False
    for route, points in routes.items():
        block = runtime.get(route)
        if isinstance(block, dict) and int(block.get('allocation_basis_points') or 0) < int(points):
            block['allocation_basis_points'] = int(points)
            bumped = True
    # The mode is the master switch: raising allocations without it would change nothing. A
    # level that enables no route leaves the shared mode alone. Other phases are not woken by
    # it: their capability allowlists ship empty and writes still need a confirmation code.
    wanted = str(shipped.get('mode') or '')
    if routes and wanted in RUNTIME_MODES:
        current = str(runtime.get('mode') or '')
        rank = RUNTIME_MODES.index(current) if current in RUNTIME_MODES else -1
        if rank < RUNTIME_MODES.index(wanted):
            runtime['mode'] = wanted
            bumped = True
    return bumped


# Providers removed from the app. Settings may still name them after an update; left alone the
# Models page would show no MAIN card and chat would hand a foreign model name to Claude Code
# without any error. Fixed here, not in main.py, because aux_engine reads settings directly.
_PROVIDER_DA_GO = {
    # Google cut Gemini CLI off for every personal account on 2026-06-18.
    'gemini-cli': 'Gemini CLI (Google đã ngắt tài khoản cá nhân)',
}
_DA_BAO_GO = set()  # warnings already printed; read_settings runs constantly

# (slot under `model`, label in the warning, keep the slot's other keys)
_MODEL_SLOTS = (
    ('main', 'model chính', False),
    ('auxiliary', 'model việc nền', True),
    ('telegram', 'model Telegram', False),  # back to "follow the main model"
)


def _nan_provider_da_go(cfg: dict) -> None:
    """Point every reference to a removed provider back at the app default, and say so.

    The default (anthropic-cli) rather than the replacement (Grok Build): the replacement needs
    an install and a sign-in the owner has not done, while the default lets chat work right away.
    """
    model = cfg.get('model') or {}
    repaired = []
    for slot, label, keep_rest in _MODEL_SLOTS:
        current = model.get(slot) or {}
        gone = current.get('provider')
        if gone not in _PROVIDER_DA_GO:
            continue
        repaired.append((label, gone))
        rest = current if keep_rest else {}
        model[slot] = {**rest, 'provider': '', 'model': ''}
    # The legacy `engine` field too, or `_effective_main` would derive the removed provider again.
    if model.get('engine') in _PROVIDER_DA_GO:
        repaired.append(('engine (legacy)', model['engine']))
        model['engine'] = 'cli'
    for label, gone in repaired:
        if (label, gone) in _DA_BAO_GO:
            continue
        _DA_BAO_GO.add((label, gone))
        _warn(
            f"[config] {label} đang trỏ vào provider đã gỡ '{gone}' ({_PROVIDER_DA_GO[gone]})"
            ' - đã đưa về mặc định. Chọn lại ở trang Models.'
        )


def _no_rong_pham_vi_bo_nao(cfg: dict) -> bool:
    """Widen `provider_kinds` and `channels` of each rollout to include today's defaults.

    Same frozen-defaults problem as `_ap_muc_mac_dinh`: machines saved while memory_canary and
    lazy_skill_canary allowed only "api" kept that list, so on a ChatGPT or Claude plan the
    saving level showed as on while every turn was rejected as provider_kind_not_allowed. The
    stored list is unioned with the default, never narrowed, so a rollout that is API-only on
    purpose (conversation_state_canary) stays that way. Returns True when something changed.
    """
    runtime = cfg.get('context_runtime')
    shipped_blocks = _DEFAULT.get('context_runtime') or {}
    if not isinstance(runtime, dict):
        return False
    widened = False
    for route, shipped in shipped_blocks.items():
        if not isinstance(shipped, dict) or 'provider_kinds' not in shipped:
            continue
        block = runtime.get(route)
        if not isinstance(block, dict):
            continue
        for field in ('provider_kinds', 'channels'):
            required = [str(item) for item in shipped.get(field) or []]
            if not required:
                continue
            present = [str(item) for item in block.get(field) or []]
            missing = [item for item in required if item not in present]
            if missing:
                block[field] = present + missing
                widened = True
    return widened


def _legacy_install_ui_lang(cfg: dict, stored: dict) -> None:
    """A settings file from before the locale block has no `ui_lang`: that install was Vietnamese.

    Reading it as '' would let the browser language silently switch an existing Vietnamese owner
    to English. Back then Naota spoke only Vietnamese, so this is a fact, not a guess. In memory only.
    """
    if stored and 'ui_lang' not in (stored.get('locale') or {}):
        cfg.setdefault('locale', {})['ui_lang'] = 'vi'


def read_settings():
    signature = _SETTINGS_SIG.get()
    cached = _SETTINGS_CACHE['cfg']
    if signature is not None and cached is not None and signature == _SETTINGS_CACHE['sig']:
        return json.loads(cached)
    merged = json.loads(json.dumps(_DEFAULT))  # a private deep copy
    _LAST_READ_FROM_BACKUP[0] = False
    stored = _read_disk_settings()
    from_backup = _LAST_READ_FROM_BACKUP[0]
    _deep_merge(merged, stored)
    _legacy_install_ui_lang(merged, stored)
    _nan_provider_da_go(merged)
    _no_rong_pham_vi_bo_nao(merged)
    _ap_muc_mac_dinh(merged)
    try:
        import secrets_store  # imported late: secrets_store imports this module

        _apply_to_secrets(merged, secrets_store.decrypt)
    except Exception as exc:
        _warn(f'[config] giải mã secret lỗi: {exc}')
    if signature is not None and not from_backup:
        _SETTINGS_CACHE['sig'] = signature
        _SETTINGS_CACHE['cfg'] = json.dumps(merged, ensure_ascii=False)
    return merged


def update_settings(patch: dict) -> dict:
    """Partial update: merge `patch` (recursively) into the current settings and save, under the lock.

    Use this for a change of a few fields; `write_settings` replaces the whole file. Returns the
    full settings as saved."""
    with _SETTINGS_LOCK:
        current = read_settings()
        _deep_merge(current, json.loads(json.dumps(patch)))
        write_settings(current)
        return current


def _call_site(depth: int) -> str:
    """The `depth` innermost frames of the function calling this one (itself included), on one line."""
    frames = traceback.format_stack(limit=depth + 1)[:-2]
    return ''.join(frames).strip().replace('\n', ' | ')


def write_settings(cfg, *, clear_account: bool = False):
    """Replace settings.json with `cfg`, a FULL config taken from read_settings() and edited.

    A save never drops the owner's password (see _keep_owner_account); only a deliberate reset
    passes `clear_account=True` (POST /auth/disable, after the password and the 2FA code).

    Safety net: a `cfg` missing most top-level keys is certainly a fragment handed over by mistake
    (it has happened three times, each time wiping the domain, password and API keys). Such a
    fragment is merged like update_settings, with a log line naming the caller."""
    if not isinstance(cfg, dict):
        raise TypeError('write_settings cần một dict cấu hình đầy đủ')
    with _SETTINGS_LOCK:
        # A fragment lacks more than half the top-level keys. A full config that leaves out one
        # section on purpose still saves as given (the account needs clear_account=True).
        absent = [name for name in _DEFAULT if name not in cfg]
        if 2 * len(absent) > len(_DEFAULT):
            trail = _call_site(3)
            _warn(
                f'[config] write_settings nhận một MẢNH (thiếu {", ".join(absent[:4])}...) - gộp '
                f'thay vì ghi đè cả file. Hãy dùng update_settings. Gọi từ: {trail[-300:]}'
            )
            cfg = _deep_merge(read_settings(), json.loads(json.dumps(cfg)))
        # Check for a blank config on what the caller gave, before the account is put back: with
        # the password restored, defaults read back from a broken file would look installed.
        _refuse_blank_overwrite(cfg)
        if not clear_account:
            cfg = _keep_owner_account(cfg)
        _encrypt_and_write(cfg)


# Account fields a save may not lose by accident. 2FA has its own guards (kept_totp and the secret
# guard in _encrypt_and_write); it is copied here only when the new block has no 2FA at all.
_OWNER_KEYS = ('username', 'password_hash', 'salt', 'env_applied')


def _keep_owner_account(cfg):
    """`cfg` with the owner's account restored if this save would drop it (a new dict then).

    Incidents of 2026-11-12 and 2026-11-22: the password vanished from settings.json, which
    leaves POST /auth/setup open to anyone, and a stranger made an account. The likely culprit was
    a test writing to the live state folder (tests/python/_live_env.py). Every legitimate path
    writes a new password; only POST /auth/disable clears it, and it says so. Anything else gets
    the account back, a security-log alert and a server-log line naming the caller."""
    incoming = cfg.get('auth')
    if isinstance(incoming, dict) and str(incoming.get('password_hash') or ''):
        return cfg
    try:
        on_disk = _read_disk_settings()
    except Exception:  # noqa: BLE001 - an unreadable file is _refuse_blank_overwrite's business
        return cfg
    saved = on_disk.get('auth')
    if not isinstance(saved, dict):
        saved = {}
    if not str(saved.get('password_hash') or ''):
        return cfg
    restored = dict(incoming) if isinstance(incoming, dict) else {}
    restored.update({name: saved[name] for name in _OWNER_KEYS if name in saved})
    if not isinstance(restored.get('totp'), dict) and isinstance(saved.get('totp'), dict):
        restored['totp'] = saved['totp']  # still encrypted; encrypting again leaves it unchanged
    callers = [
        f'{os.path.basename(frame.filename)}:{frame.lineno} {frame.name}'
        for frame in traceback.extract_stack(limit=8)[:-2]
    ]
    where = ' | '.join(callers)
    _warn(
        "[config] REFUSED to drop the owner's password from settings.json; the account was kept. "
        f'Called from: {where[-400:]}'
    )
    _log_security_event(
        'account_clear_blocked',
        user=str(saved.get('username') or ''),
        source='write_settings',
        detail=f'from {where[-260:]}',
    )
    return {**cfg, 'auth': restored}


def _da_cai_dat(d) -> bool:
    """This config belongs to an installed machine: setup finished or an admin password set."""
    if not isinstance(d, dict):
        d = {}
    if d.get('setup_done'):
        return True
    return bool(str((d.get('auth') or {}).get('password_hash') or ''))


def _refuse_blank_overwrite(cfg) -> None:
    """Last net: never save a BLANK config over an installed machine.

    Blank means no account and, compared with the file, sections the owner customised (models,
    channels, workspace name) back at their defaults: the fingerprint of a failed read that
    returned defaults. Saving it would erase the account, models, keys and channels, so refuse
    loudly. A deliberate account reset (full config, auth popped, clear_account=True) passes,
    since every other section keeps its value from disk."""
    if _da_cai_dat(cfg) or not SETTINGS_PATH.exists():
        return
    try:
        on_disk = _read_disk_settings()
    except SettingsUnreadable:
        on_disk = None  # the real file cannot be read, all the more reason not to overwrite it
    if on_disk is None:
        reverted = ['(không đọc được file trên đĩa)']
    else:
        if not _da_cai_dat(on_disk):
            return
        reverted = [
            name
            for name, value in on_disk.items()
            if name not in ('auth', 'setup_done')
            and name in _DEFAULT
            and value != _DEFAULT[name]
            and cfg.get(name) == _DEFAULT[name]
        ]
        if not reverted:
            return
    trail = _call_site(4)
    _warn(
        f'[config] CHẶN ghi settings.json: cấu hình mới mất tài khoản và đưa {", ".join(reverted[:5])} '
        f'về mặc định trong khi file trên đĩa đã cài đặt. Gọi từ: {trail[-400:]}'
    )
    raise SettingsUnreadable('Từ chối ghi một cấu hình trống đè lên máy đã cài đặt')


def _keep_totp_blob(out) -> None:
    """2FA still on but its secret read back empty (key lost): keep the encrypted blob from disk.

    Writing "" would destroy it for good, even if the right key came back later. A real switch-off
    (totp_tat) sets enabled False, so it never lands here."""
    totp_block = (out.get('auth') or {}).get('totp')
    if not isinstance(totp_block, dict) or not totp_block.get('enabled'):
        return
    if str(totp_block.get('secret') or ''):
        return
    stored = _read_disk_settings()
    previous = ((stored.get('auth') or {}).get('totp') or {}).get('secret')
    previous = str(previous or '')
    if previous:
        totp_block['secret'] = previous


def _encrypt_and_write(cfg):
    # Encrypt a deep copy, so the caller's plaintext dict stays usable.
    out = json.loads(json.dumps(cfg))
    try:
        import secrets_store

        _apply_to_secrets(out, secrets_store.encrypt)  # idempotent on enc:/plain: values
    except Exception as exc:
        _warn(f'[config] mã hoá secret lỗi: {exc}')
    with contextlib.suppress(Exception):
        _keep_totp_blob(out)
    try:
        _keep_undecryptable_secrets(out)
    except Exception as exc:  # noqa: BLE001 - a broken guard must not block the save
        _warn(f'[config] giữ secret khi khoá lệch lỗi: {exc}')
    try:
        # Stamp before writing: a check landing in between sees the new stamp with the old file,
        # which the grace period of auth_guard_check absorbs (the other order has the same gap).
        _record_auth_stamp(out.get('auth'))
    except Exception as exc:  # noqa: BLE001 - detection must never refuse a save
        _warn(f'[config] auth stamp: {type(exc).__name__}: {exc}')
    _atomic_write_settings(json.dumps(out, ensure_ascii=False, indent=2))


# ---- Account block changed outside Naota ----
# Someone with a shell on a VPS once changed the username, password and 2FA by editing
# settings.json; nothing signed the owner out, so they noticed by chance. Every save through
# write_settings records a fingerprint of the account block in .auth_stamp.json. When the file's
# block stops matching, something else wrote it: Naota ends all sessions, logs it and tells the
# owner. This detects and does not prevent; whoever can write the file can rewrite the stamp.
_GUARD_STATE = {'sig': None, 'pending': 0.0}
AUTH_GUARD_GRACE = 2.0


def _stamp_file() -> Path:
    return SETTINGS_PATH.with_name('.auth_stamp.json')


def _short_digest(*values) -> str:
    joined = '\x1f'.join(str(value or '') for value in values)
    return hashlib.sha256(joined.encode('utf-8')).hexdigest()[:32]


def _account_digests(block) -> dict:
    """A digest per part of the stored account block, so a mismatch can name what changed."""
    if not isinstance(block, dict):
        block = {}
    totp_block = block.get('totp')
    if not isinstance(totp_block, dict):
        totp_block = {}
    codes = totp_block.get('recovery')
    if not isinstance(codes, list):
        codes = []
    code_marks = [
        f'{code.get("hash")}:{code.get("salt")}' for code in codes if isinstance(code, dict)
    ]
    name = str(block.get('username') or '').strip().casefold()
    return {
        'username': _short_digest(name),
        'password': _short_digest(block.get('password_hash'), block.get('salt')),
        '2fa': _short_digest(
            bool(totp_block.get('enabled')), totp_block.get('secret'), *code_marks
        ),
    }


def _fingerprint(digests: dict) -> str:
    return hashlib.sha256(json.dumps(digests, sort_keys=True).encode('utf-8')).hexdigest()


def _load_stamp() -> dict:
    try:
        stamp = json.loads(_stamp_file().read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        return {}
    if isinstance(stamp, dict) and stamp.get('fp'):
        return stamp
    return {}


def _blank_digest(part: str) -> str:
    return _account_digests({})[part]


# Security-log events that can only happen once an owner account exists.
_OWNER_EVENTS = {
    'login_ok',
    'login_new_network',
    'setup',
    'password_changed',
    'username_changed',
    '2fa_enabled',
    'env_account_created',
    'env_account_reset',
}


def _had_owner(stamp: dict, cfg=None) -> bool:
    """For a stamp older than the owner mark (or none): did this machine ever have an owner?"""
    digests = stamp.get('parts')
    if not isinstance(digests, dict):
        digests = {}
    for part in ('password', '2fa'):
        if digests.get(part) not in (None, _blank_digest(part)):
            return True
    with contextlib.suppress(Exception):
        if totp_enabled(cfg) or totp_hong(cfg):
            return True
    try:
        import security_log

        return bool(security_log.recent(1, _OWNER_EVENTS))
    except Exception:  # noqa: BLE001
        return False


def _save_stamp(digests: dict, *, owner=None) -> None:
    """Write the account fingerprint. The owner mark is sticky: once True it stays True, so a
    password that later vanishes does not make Naota look freshly installed (owner_known). Only
    release_owner (POST /auth/disable) writes False."""
    previous = _load_stamp()
    if owner is None:
        if 'owner' in previous:
            owner = bool(previous.get('owner'))
        else:
            owner = _had_owner(previous)
        owner = owner or digests.get('password') != _blank_digest('password')
    target = _stamp_file()
    staging = _staging_name(target)
    record = {
        'fp': _fingerprint(digests),
        'parts': digests,
        'owner': bool(owner),
        'ts': time.time(),
    }
    staging.write_text(json.dumps(record), encoding='utf-8')
    os.replace(staging, target)
    with contextlib.suppress(OSError):
        os.chmod(target, 0o600)


def _record_auth_stamp(stored_auth) -> None:
    digests = _account_digests(stored_auth)
    if _load_stamp().get('fp') != _fingerprint(digests):
        _save_stamp(digests)


def owner_known(cfg=None) -> bool:
    """True when this machine has had an owner account, password or not.

    Incident of 2026-11-22: with the password gone Naota looked new and offered the account form
    to anyone. With an owner on record that form stays shut to other devices (main.auth_setup).
    The sticky mark answers; stamps older than the mark fall back to evidence (`_had_owner`)."""
    stamp = _load_stamp()
    if 'owner' not in stamp:
        return _had_owner(stamp, cfg)
    return bool(stamp.get('owner'))


def release_owner() -> None:
    """Login was turned off on purpose (POST /auth/disable): the next account form is a first one."""
    with _SETTINGS_LOCK:
        try:
            stored = _read_disk_settings()
            _save_stamp(_account_digests(stored.get('auth')), owner=False)
        except Exception as exc:  # noqa: BLE001
            _warn(f'[config] release_owner: {type(exc).__name__}: {exc}')


# tools/reset_auth.py leaves a mark when the owner, at the machine, asks to set a new password
# from any device. It lasts a day and the next account created uses it up.
SETUP_REOPEN_SEC = 24 * 3600


def _reopen_mark() -> Path:
    return SETTINGS_PATH.with_name('.setup_reopen')


def setup_reopen_valid() -> bool:
    try:
        stamped = json.loads(_reopen_mark().read_text(encoding='utf-8')).get('ts')
        stamped = float(stamped or 0)
    except Exception:  # noqa: BLE001 - absent or unreadable means not reopened
        return False
    age = time.time() - stamped
    return -300 <= age <= SETUP_REOPEN_SEC


def clear_setup_reopen() -> None:
    with contextlib.suppress(OSError):
        _reopen_mark().unlink()


def setup_locked(cfg=None) -> bool:
    """Only the machine itself may open the account form: no account now, an owner before, and no
    fresh reopen mark from the reset tool."""
    cfg = cfg or read_settings()
    if auth_enabled(cfg):
        return False
    return owner_known(cfg) and not setup_reopen_valid()


def _end_sessions_after_outside_change(changed) -> None:
    ended = len(SESSIONS)
    clear_sessions()
    with contextlib.suppress(Exception):
        import security_log

        security_log.record(
            'auth_changed_outside',
            detail=f'changed={",".join(changed)}; sessions_ended={ended}',
            source='settings.json',
        )
        security_log.forget_networks()
    _warn(
        f'[auth] settings.json: the account block ({", ".join(changed)}) was changed OUTSIDE Naota. '
        f'All {ended} sessions were ended.'
    )


def auth_guard_check(grace: float = None):
    """Compare the stored account block with the last one Naota wrote.

    Returns None when all is well, or {"changed": [parts]} once, the first time an outside edit
    is confirmed (sessions already ended, event logged). Cheap per request: nothing is re-read
    while the file signature is unchanged. A mismatch must persist for `grace` seconds, so another
    Naota process (stamp first, file a moment later) is never mistaken for an attack. With no
    stamp yet the current block is adopted silently."""
    if grace is None:
        grace = AUTH_GUARD_GRACE
    with _SETTINGS_LOCK:
        # Same in-memory signature read_settings uses: valid_session calls this on every
        # signed-in request, so no stat on the event loop here.
        signature = _SETTINGS_SIG.get()
        if signature is None or signature == _GUARD_STATE['sig']:
            return None
        try:
            stored = json.loads(SETTINGS_PATH.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001 - read_settings handles a broken file
            return None
        if not isinstance(stored, dict):
            return None
        digests = _account_digests(stored.get('auth'))
        stamp = _load_stamp()
        if not stamp:
            try:
                _save_stamp(digests)
            except Exception:  # noqa: BLE001
                return None
            _GUARD_STATE.update(sig=signature, pending=0.0)
            return None
        if stamp.get('fp') == _fingerprint(digests):
            _GUARD_STATE.update(sig=signature, pending=0.0)
            return None
        now = time.time()
        if grace > 0:
            first_seen = _GUARD_STATE['pending']
            if not first_seen:
                _GUARD_STATE['pending'] = now
                return None
            if now - first_seen < grace:
                return None
        before = stamp.get('parts')
        if not isinstance(before, dict):
            before = {}
        changed = [part for part in digests if digests[part] != before.get(part)] or ['auth']
        with contextlib.suppress(Exception):
            _save_stamp(digests)
        _GUARD_STATE.update(sig=signature, pending=0.0)
        _end_sessions_after_outside_change(changed)
        return {'changed': changed}


def _keep_undecryptable_secrets(out):
    """Never save an empty value over a secret this machine cannot decrypt.

    With a mismatched `.secret_key` (rebuilt volume, key lost or copied from elsewhere) every
    secret reads as "", and saving that dict would overwrite the encrypted values for good, even
    if the right key came back. Since the admin password from env is applied with a save at boot
    on most hosted installs, a temporary fault would turn into permanent loss.

    Rule: the stored value is "enc:..." that does not decrypt here and the new one is empty or
    missing, so keep the stored one. With the right key nothing is touched (clearing a key works),
    and a newly typed non-empty value always wins."""
    if not SETTINGS_PATH.exists():
        return
    import secrets_store

    stored = _read_disk_settings()
    for dotted in _SECRET_PATHS:
        if dotted == 'auth.totp.secret':
            # 2FA has its own guard (_keep_totp_blob, while enabled). Turning 2FA off with a
            # mismatched key must clear the secret, not bring it back here.
            continue
        branch = dotted.split('.')[:-1]
        for old_holder, name in _secret_keys(stored, dotted):
            old_value = old_holder.get(name)
            undecryptable = isinstance(old_value, str) and old_value.startswith('enc:')
            if not undecryptable or secrets_store.decrypt(old_value):
                continue
            new_holder = out
            for step in branch:
                if not isinstance(new_holder.get(step), dict):
                    new_holder[step] = {}
                new_holder = new_holder[step]
            if not new_holder.get(name):
                new_holder[name] = old_value


# Whether ELEVENLABS_API_KEY in os.environ was put there by apply_tool_env (so it may remove it).
_ELEVENLABS_FROM_SETTINGS = False


def apply_tool_env(cfg=None):
    """Export shared secrets from Settings into os.environ so tools started by the CLI engines
    (Claude Code, Codex, through their Bash) inherit them. Today: the ElevenLabs key as
    ELEVENLABS_API_KEY, which video-use needs for transcription when editing video.

    Every child of the server inherits it; accepted, since any process of the same user can read
    settings.json and .secret_key anyway and the key only covers TTS. A key removed in Settings is
    removed from the environment, but a variable the user set in their shell is left alone. Runs
    at startup and after the voice settings are saved."""
    global _ELEVENLABS_FROM_SETTINGS
    try:
        if cfg is None:
            cfg = read_settings()
        key = ((cfg.get('voice') or {}).get('elevenlabs_key') or '').strip()
        if key and not key.startswith('••••'):  # skip a masked value echoed back by the client
            os.environ['ELEVENLABS_API_KEY'] = key
            _ELEVENLABS_FROM_SETTINGS = True
        elif not key and _ELEVENLABS_FROM_SETTINGS:
            os.environ.pop('ELEVENLABS_API_KEY', None)
            _ELEVENLABS_FROM_SETTINGS = False
    except Exception as exc:
        _warn(f'[config] apply_tool_env lỗi: {exc}')
    # Child Python helpers on Windows would crash printing Unicode to a cp1252 console.
    child_utf8_env()


def child_utf8_env(env=None, os_name=None) -> dict:
    """On Windows, make every child process Naota starts (engine CLIs, and the shell commands and
    scripts they run) print UTF-8. Without it a Python child writing Vietnamese to a pipe uses
    cp1252 and dies with UnicodeEncodeError. PYTHONUTF8 enables UTF-8 mode; PYTHONIOENCODING also
    covers old or embedded interpreters. Values the user set are kept. Applied on import, before
    any engine starts, and again from apply_tool_env. Does nothing on other systems."""
    if env is None:
        env = os.environ
    if (os_name or os.name) != 'nt':
        return env
    for variable, value in (('PYTHONUTF8', '1'), ('PYTHONIOENCODING', 'utf-8')):
        if not env.get(variable):
            env[variable] = value
    return env


child_utf8_env()


# ---- Password ----
def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    derived = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt.encode('utf-8'), 120_000)
    return derived.hex(), salt


def auth_enabled(cfg=None):
    settings = cfg or read_settings()
    return bool(settings.get('auth', {}).get('password_hash'))


_TRUTHY = ('1', 'true', 'yes', 'on')
_FALSY = ('0', 'false', 'no', 'off')
_LOOPBACK_HOSTS = ('127.0.0.1', 'localhost', '::1')


def require_login():
    """Must every visitor sign in (forcing account setup when there is no password yet)?

    - The built-in remote access (Cloudflare Tunnel, remote_tunnel.py) is on: yes. It wins even
      over NAOTA_REQUIRE_LOGIN=0, because it publishes a localhost-only server the bind address
      below cannot reveal.
    - NAOTA_REQUIRE_LOGIN=1/0 forces it either way.
    - Otherwise yes whenever the server listens beyond loopback (NAOTA_HOST=0.0.0.0 on Docker,
      Hostinger, a VPS): the engines run with full rights and must not be open to anyone."""
    with contextlib.suppress(Exception):
        if (read_settings().get('remote_tunnel') or {}).get('enabled'):
            return True
    forced = os.getenv('NAOTA_REQUIRE_LOGIN', '').strip().lower()
    if forced in _TRUTHY:
        return True
    if forced in _FALSY:
        return False
    # Fail closed: any bind that is not loopback (0.0.0.0, ::, a LAN address) counts as public.
    # Localhost behind a tunnel of one's own should set NAOTA_REQUIRE_LOGIN=1.
    bind = os.getenv('NAOTA_HOST', '127.0.0.1').strip().lower()
    return bind not in _LOOPBACK_HOSTS


def gate_active():
    """Does a request need a valid session (a password is set, or login is mandatory)?"""
    return auth_enabled() or require_login()


def clean_password(password) -> str:
    """The password as STORED: surrounding whitespace removed.

    Phone keyboards add a space after an autocompleted word and a value pasted into a hosting
    panel can carry one; an invisible space must not decide whether the owner gets in. Every
    place that stores a password goes through here; `verify_password` accepts both forms."""
    return str(password or '').strip()


def verify_password(password, cfg=None):
    """Try the exact text first (older hashes may include a space), then the cleaned form, so a
    stray space never locks the owner out. Whitespace alone never matches."""
    account = (cfg or read_settings()).get('auth', {})
    if not account.get('password_hash') or not clean_password(password):
        return False
    for candidate in dict.fromkeys((str(password), clean_password(password))):
        digest, _ = hash_password(candidate, account.get('salt'))
        if secrets.compare_digest(digest, account['password_hash']):
            return True
    return False


def username_matches(typed, cfg=None) -> bool:
    """Usernames are not secrets: case and surrounding spaces do not matter (phones capitalise the
    first letter by themselves, and "Phong" against "phong" must not look like a wrong password)."""
    account = (cfg or read_settings()).get('auth', {}) or {}
    expected = str(account.get('username') or '').strip().casefold()
    if not expected:
        return False
    return str(typed or '').strip().casefold() == expected


# ---- Two-factor login (TOTP). The maths is in totp.py; this only stores it ----
_BLANK_TOTP = {'enabled': False, 'secret': '', 'recovery': [], 'last_step': 0}


def _totp_block(cfg=None):
    account = (cfg or read_settings()).get('auth', {}) or {}
    block = account.get('totp') or {}
    return block if isinstance(block, dict) else {}


def totp_enabled(cfg=None):
    """Is 2FA really on? A secret not yet confirmed with a correct code does not count: switching
    on before the owner's app proves it makes the right codes would lock them out."""
    block = _totp_block(cfg)
    return bool(block.get('enabled')) and bool(block.get('secret'))


def kept_totp(cfg=None) -> dict:
    """`{"totp": ...}` to carry into a NEW `auth` object, or `{}` when there is nothing to keep.

    Turning login off keeps the 2FA block, so whatever creates the account again (setup page,
    NAOTA_ADMIN_PASSWORD at boot) must not replace `auth` wholesale and lose it."""
    block = ((cfg or read_settings()).get('auth') or {}).get('totp')
    if isinstance(block, dict) and block.get('enabled'):
        return {'totp': block}
    return {}


def totp_secret(cfg=None):
    return str(_totp_block(cfg).get('secret') or '')


def _raw_settings_or_none():
    """settings.json parsed without any processing; {} with no file, None when it cannot be read."""
    if not SETTINGS_PATH.exists():
        return {}
    try:
        return json.loads(SETTINGS_PATH.read_text(encoding='utf-8'))
    except Exception:
        return None


def totp_hong(cfg=None):
    """2FA is ON in the file but its secret does NOT decrypt, usually because .secret_key in
    STATE_DIR was lost or replaced (new volume, state copied without hidden files) or the
    cryptography library is missing.

    This used to fail open in silence: totp_enabled said False, the login gate stopped asking for
    a code and the password alone let anyone in. It must show (UI and log) and the gate must fail
    closed, accepting recovery codes, which are hashed rather than encrypted and so survive."""
    stored = _raw_settings_or_none()
    if stored is None:
        return False
    block = (stored.get('auth') or {}).get('totp') or {}
    on_with_secret = (
        isinstance(block, dict) and block.get('enabled') and str(block.get('secret') or '').strip()
    )
    if not on_with_secret:
        return False
    return not totp_secret(cfg)  # stored secret present, readable value empty: decryption failed


def _value_at(tree, dotted):
    node = tree
    for step in dotted.split('.'):
        node = node.get(step) if isinstance(node, dict) else None
    return node


def secret_paths_hong():
    """Secret fields stored encrypted that decrypt to EMPTY (key lost), for a loud startup line;
    otherwise the only trace was a generic secrets_store message that scrolled away."""
    stored = _raw_settings_or_none()
    if stored is None:
        return []
    settings = read_settings()
    broken = []
    for dotted in _SECRET_PATHS:
        # Expand a trailing '*' into the real keys first, or `packs.tokens.<host>` entries would
        # never be reported.
        for _holder, name in _secret_keys(settings, dotted):
            concrete = dotted[:-1] + name if dotted.endswith('*') else dotted
            raw = _value_at(stored, concrete)
            readable = _value_at(settings, concrete)
            if isinstance(raw, str) and raw.startswith('enc:') and not (readable or ''):
                broken.append(concrete)
    return broken


def totp_last_step(cfg=None):
    try:
        return int(_totp_block(cfg).get('last_step') or 0)
    except (TypeError, ValueError):
        return 0


def totp_recovery_left(cfg=None):
    codes = _totp_block(cfg).get('recovery')
    if not isinstance(codes, list):
        return 0
    return len(codes)


def totp_set(secret='', enabled=None, recovery=None, last_step=None):
    """Save the 2FA settings; any argument left as None keeps its current value."""
    settings = read_settings()
    account = settings.setdefault('auth', {})
    block = account.get('totp')
    if not isinstance(block, dict):
        block = dict(_BLANK_TOTP, recovery=[])
    if secret is not None:
        block['secret'] = secret
    if enabled is not None:
        block['enabled'] = bool(enabled)
    if recovery is not None:
        # Hashed like a password: a recovery code is a credential.
        hashed = []
        for code in recovery:
            digest, salt = hash_password(code)
            hashed.append({'hash': digest, 'salt': salt})
        block['recovery'] = hashed
    if last_step is not None:
        block['last_step'] = int(last_step)
    account['totp'] = block
    write_settings(settings)
    return block


def totp_tat():
    """Switch 2FA off completely: secret, recovery codes and used-step mark all cleared."""
    settings = read_settings()
    settings.setdefault('auth', {})['totp'] = dict(_BLANK_TOTP, recovery=[])
    write_settings(settings)


def totp_ghi_buoc(step):
    """Remember the TOTP step just used, so that code cannot be replayed within its 30 seconds."""
    totp_set(secret=None, last_step=int(step))


def totp_dung_ma_khoi_phuc(code):
    """Use up one recovery code. True when it matches, and it is then REMOVED from the list:
    a one-time code must really be one-time, or a photographed sheet would open the door forever.
    """
    import totp as totp_math

    normalised = totp_math.chuan_hoa_ma_khoi_phuc(code)
    if not normalised:
        return False
    settings = read_settings()
    block = (settings.get('auth', {}) or {}).get('totp') or {}
    codes = block.get('recovery')
    if not isinstance(codes, list):
        return False
    for index, entry in enumerate(codes):
        if not isinstance(entry, dict):
            continue
        digest, _ = hash_password(normalised, entry.get('salt'))
        if not secrets.compare_digest(digest, str(entry.get('hash') or '')):
            continue
        del codes[index]
        block['recovery'] = codes
        settings['auth']['totp'] = block
        write_settings(settings)
        return True
    return False


# ---- Sign-in sessions (on disk, so a restart signs nobody out) ----
# The store maps a session KEY to the time it was last renewed, so sessions expire. The key is the
# SHA-256 of the cookie token: the file proves a token is valid once someone presents it but
# cannot be turned back into one, so reading `.sessions.json` (an engine with file access, a
# backup, a copied state folder) no longer signs anyone in. Files from older versions held raw
# tokens and are converted on load; going back to such a version signs every device out once.
_SESS_PATH = STATE_DIR / '.sessions.json'
_SESSION_TTL = 30 * 86400  # 30 days
_SHA256_HEX = re.compile(r'^[0-9a-f]{64}$')


def _session_key(token) -> str:
    """The stored form of a sign-in token: its SHA-256, never the token; "" for no token."""
    if not token:
        return ''
    return hashlib.sha256(str(token).encode('utf-8')).hexdigest()


def _stored_session_key(stored) -> str:
    """A key as read from disk; a raw token left by an older version is hashed here."""
    text = str(stored or '')
    if _SHA256_HEX.match(text):
        return text
    return _session_key(text)


# Set when a store file still held raw tokens; both files are rewritten once loaded.
_RAW_TOKENS_ON_DISK = [False]


def _load_sessions():
    try:
        if not _SESS_PATH.exists():
            return {}
        stored = json.loads(_SESS_PATH.read_text(encoding='utf-8'))
        if isinstance(stored, list):  # oldest format: bare tokens, count them as just created
            stored = {token: time.time() for token in stored}
        if not isinstance(stored, dict):
            return {}
        loaded = {}
        for name, stamp in stored.items():
            session_key = _stored_session_key(name)
            if not session_key:
                continue
            if session_key != name:
                _RAW_TOKENS_ON_DISK[0] = True
            loaded[session_key] = float(stamp)
        return loaded
    except Exception:
        return {}


SESSIONS = _load_sessions()


def _write_owner_only(target: Path, text: str) -> None:
    """Write `text`, then limit the file to its owner like .secret_key and .hub_token (no-op on
    Windows). A failed write raises; a failed permission change does not."""
    target.write_text(text, encoding='utf-8')
    with contextlib.suppress(Exception):
        os.chmod(target, 0o600)


def _save_sessions():
    with contextlib.suppress(Exception):
        _write_owner_only(_SESS_PATH, json.dumps(SESSIONS))


def _persist_session_stores():
    _save_sessions()
    _save_session_meta()


def new_session(ip: str = '', ua: str = '', remember: bool = True):
    """Start a sign-in session and return its cookie token; only the hash is kept.
    remember=False means "Keep me signed in" was left unticked (see _SHORT_SESSION_IDLE)."""
    token = secrets.token_urlsafe(32)
    session_key = _session_key(token)
    SESSIONS[session_key] = time.time()
    _save_sessions()
    if ip or ua:
        note_session_device(token, ip, ua)
    if not remember:
        SESSION_META.setdefault(session_key, {})['remember'] = False
        _save_session_meta()
    return token


# "Keep me signed in" unticked, for a device that is not one's own: the cookie has no max_age and
# dies with the browser. Browsers that restore sessions (or phones that never close them) would
# keep it anyway, so the server also ends such a session after a few idle hours, and a day after
# sign-in at the latest. An open dashboard polls every few seconds, so active use never idles out.
# The flag lives in SESSION_META; sessions without it (all older ones) count as remembered.
_SHORT_SESSION_IDLE = 4 * 3600
_SHORT_SESSION_MAX = 24 * 3600


def _is_remembered(session_key) -> bool:
    meta = SESSION_META.get(session_key) or {}
    return meta.get('remember') is not False


def session_remembered(token) -> bool:
    return _is_remembered(_session_key(token))


def _short_session_ended(session_key, now: float) -> bool:
    meta = SESSION_META.get(session_key) or {}
    if meta.get('remember') is not False:
        return False
    signed_in = float(meta.get('created') or SESSIONS.get(session_key) or 0)
    last_seen = float(meta.get('last') or signed_in)
    return now - signed_in > _SHORT_SESSION_MAX or now - last_seen > _SHORT_SESSION_IDLE


def _session_expired(session_key, now: float) -> bool:
    if now - SESSIONS.get(session_key, 0) > _SESSION_TTL:
        return True
    return _short_session_ended(session_key, now)


def valid_session(token):
    if not token:
        return False
    with contextlib.suppress(Exception):
        auth_guard_check()  # an account edited outside Naota ends every session
    session_key = _session_key(token)
    if session_key not in SESSIONS:
        return False
    if not _session_expired(session_key, time.time()):
        return True
    SESSIONS.pop(session_key, None)
    SESSION_META.pop(session_key, None)
    _persist_session_stores()
    return False


# Sliding expiry (2026-11-10). Sessions used to die 30 days after sign-in however busy they were,
# together with the cookie, and an open tab kept chatting over its WebSocket while every HTTP
# call (chat images included) quietly got 401. Now at most once a day _auth_guard moves a live
# session's timestamp forward and re-issues the cookie; 30 idle days still end it. The original
# sign-in time moves to SESSION_META so the device list keeps showing it.
_SESSION_RENEW_AFTER = 86400


def renew_session(token) -> bool:
    """Push forward a live session last renewed over a day ago. True = the caller re-issues the cookie."""
    session_key = _session_key(token)
    renewed_at = SESSIONS.get(session_key) if session_key else None
    if renewed_at is None:
        return False
    age = time.time() - renewed_at
    if age < _SESSION_RENEW_AFTER or age > _SESSION_TTL:
        return False
    if not _is_remembered(session_key):
        return False  # re-issuing would give an unticked sign-in a 30-day cookie
    SESSION_META.setdefault(session_key, {}).setdefault('created', renewed_at)
    SESSIONS[session_key] = time.time()
    _persist_session_stores()
    return True


def _forget_session(session_key):
    SESSIONS.pop(session_key, None)
    SESSION_META.pop(session_key, None)
    _persist_session_stores()


def drop_session(token):
    _forget_session(_session_key(token))


def clear_sessions(keep: str = ''):
    """End every session, or all but `keep` (the device asking to sign out its other devices)."""
    survivor = _session_key(keep)
    survivor_stamp = SESSIONS.get(survivor) if survivor else None
    survivor_meta = SESSION_META.get(survivor) if survivor else None
    SESSIONS.clear()
    SESSION_META.clear()
    if survivor_stamp is not None:
        SESSIONS[survivor] = survivor_stamp
        if survivor_meta:
            SESSION_META[survivor] = survivor_meta
    _persist_session_stores()


def other_session_count(token) -> int:
    """Sessions held besides the one of `token`: what "sign out my other devices" would end."""
    own = 1 if _session_key(token) in SESSIONS else 0
    return max(0, len(SESSIONS) - own)


def live_session_keys() -> list:
    """Store keys (token SHA-256) of every valid session, for callers that keep a hash of a sign-in
    instead of the token, such as push subscriptions. A key cannot be used to sign in."""
    with contextlib.suppress(Exception):
        auth_guard_check()
    now = time.time()
    return [session_key for session_key in list(SESSIONS) if not _session_expired(session_key, now)]


# ---- Device details per session ----
# A separate file keyed like .sessions.json. Tokens and full keys never reach the dashboard: it
# sees session_id(token), the first 16 characters of the key.
_SESS_META_PATH = STATE_DIR / '.sessions_meta.json'
_META_FLUSH_INTERVAL = 300.0
_META_FLUSHED_AT = [0.0]


def _load_session_meta():
    try:
        stored = json.loads(_SESS_META_PATH.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(stored, dict):
        return {}
    loaded = {}
    for name, details in stored.items():
        session_key = _stored_session_key(name)
        if session_key != name:
            _RAW_TOKENS_ON_DISK[0] = True
        if isinstance(details, dict) and session_key in SESSIONS:
            loaded[session_key] = details
    return loaded


SESSION_META = _load_session_meta()


def _save_session_meta():
    live = {key: details for key, details in SESSION_META.items() if key in SESSIONS}
    with contextlib.suppress(Exception):
        _write_owner_only(_SESS_META_PATH, json.dumps(live))
    _META_FLUSHED_AT[0] = time.time()


if _RAW_TOKENS_ON_DISK[0]:
    # Rewrite in hashed form right away, so raw tokens leave the disk as soon as this version runs.
    _persist_session_stores()


def _public_id(key) -> str:
    return str(key or '')[:16]


def session_id(token) -> str:
    """A session's id as the dashboard knows it."""
    digest = hashlib.sha256(str(token or '').encode('utf-8')).hexdigest()
    return _public_id(digest)


def note_session_device(token, ip: str = '', ua: str = ''):
    session_key = _session_key(token)
    if not session_key or session_key not in SESSIONS:
        return
    address = str(ip or '')[:64]
    SESSION_META[session_key] = {
        'ip': address,
        'ua': str(ua or '')[:200],
        'last': time.time(),
        'last_ip': address,
    }
    _save_session_meta()


def touch_session(token, ip: str = ''):
    """Record activity: in memory on every request, flushed to disk every few minutes at most."""
    session_key = _session_key(token)
    meta = SESSION_META.get(session_key)
    if meta is None:
        if session_key not in SESSIONS:
            return
        meta = SESSION_META.setdefault(session_key, {})
    meta['last'] = time.time()
    if ip:
        meta['last_ip'] = str(ip)[:64]
    if time.time() - _META_FLUSHED_AT[0] > _META_FLUSH_INTERVAL:
        _save_session_meta()


def _describe_session(session_key, renewed_at, current_key) -> dict:
    meta = SESSION_META.get(session_key) or {}
    first_ip = meta.get('ip', '')
    return {
        'id': _public_id(session_key),
        'created': float(meta.get('created') or renewed_at or 0),
        'last': float(meta.get('last') or renewed_at or 0),
        'ip': first_ip,
        'last_ip': meta.get('last_ip') or first_ip,
        'ua': meta.get('ua', ''),
        'remember': _is_remembered(session_key),
        'current': bool(current_key) and session_key == current_key,
    }


def list_sessions(current: str = '') -> list:
    now = time.time()
    current_key = _session_key(current)
    rows = [
        _describe_session(key, renewed_at, current_key)
        for key, renewed_at in SESSIONS.items()
        if now - float(renewed_at or 0) <= _SESSION_TTL and not _short_session_ended(key, now)
    ]
    rows.sort(key=lambda row: (not row['current'], -row['last']))
    return rows


def drop_session_by_id(sid: str) -> bool:
    wanted = str(sid or '')
    for session_key in list(SESSIONS):
        if _public_id(session_key) == wanted:
            _forget_session(session_key)
            return True
    return False


# ---- API tokens for clients outside the browser (CLI, scripts, cron) ----
# Browser sessions are nameless, last 30 days and cannot be revoked one by one. A credential
# copied to another machine needs a NAME (whose is it), individual REVOCATION, and must never
# sit on disk in a reusable form. Scope `full` equals a dashboard sign-in (no new power, just
# another kind of credential); `chat` only reaches the conversation routes.
_TOKENS_PATH = STATE_DIR / '.api_tokens.json'
TOKEN_PREFIX = 'nts_'
# Allow-list for scope `chat`, matched as path prefixes. Anything missing is refused, as every
# other fence in Naota fails closed.
TOKEN_SCOPE_CHAT = ('/chat', '/version', '/health', '/sessions')
# Scope `sync` (2026-11-20) can only store Claude Code / Codex transcripts (POST /chat/external,
# chat_bridge `log_transcript`). Naota Gate mints one when the owner enables Naota Sync from an
# outside AI: the same reach naota_chat_note has, with no chat turn and no reading.
TOKEN_SCOPE_SYNC = ('/chat/external',)
TOKEN_SCOPES = ('full', 'chat', 'sync')


def _load_tokens():
    with contextlib.suppress(Exception):
        if _TOKENS_PATH.exists():
            stored = json.loads(_TOKENS_PATH.read_text(encoding='utf-8'))
            if isinstance(stored, list):
                return [entry for entry in stored if isinstance(entry, dict)]
    return []


def _save_tokens(items):
    try:
        _write_owner_only(_TOKENS_PATH, json.dumps(items, ensure_ascii=False, indent=2))
    except Exception as exc:
        _warn(f'[auth] không ghi được token: {exc}')


def _digest_token(token: str) -> str:
    return hashlib.sha256(str(token or '').encode('utf-8')).hexdigest()


def _without_hash(entry: dict) -> dict:
    return {name: value for name, value in entry.items() if name != 'hash'}


def create_api_token(name: str, scope: str = 'full') -> dict:
    """Mint a token. The raw value is returned this one time; the disk only ever holds its hash."""
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    label = str(name or '').strip() or 'không tên'
    entry = {
        'id': 'tok_' + secrets.token_hex(6),
        'name': label[:60],
        'scope': str(scope) if str(scope) in TOKEN_SCOPES else 'full',
        'hash': _digest_token(raw),
        'prefix': raw[:12],
        'created_at': time.time(),
        'last_used_at': 0.0,
    }
    _save_tokens([*_load_tokens(), entry])
    return {**_without_hash(entry), 'token': raw}


def list_api_tokens():
    """Every token without its hash: there is no reason for the hash to leave the disk."""
    return [_without_hash(entry) for entry in _load_tokens()]


def revoke_api_token(token_id: str) -> bool:
    every = _load_tokens()
    target = str(token_id or '')
    remaining = [entry for entry in every if entry.get('id') != target]
    if len(remaining) == len(every):
        return False
    _save_tokens(remaining)
    return True


def _scope_allows(scope: str, path) -> bool:
    if scope == 'sync':
        return str(path) in TOKEN_SCOPE_SYNC
    if scope == 'chat' and path:
        # Audit 2026-11-05: a bare startswith let "/chat" reach "/chatbots*" (create, edit and
        # delete bots, read their logs). A listed path covers itself and what lies under it only.
        wanted = str(path)
        return any(
            wanted == allowed or wanted.startswith(allowed + '/') for allowed in TOKEN_SCOPE_CHAT
        )
    return True


def verify_api_token(raw: str, path: str = ''):
    """The token's entry (hash removed) when it is valid for `path`, else None.

    Hashes are compared with compare_digest: a plain string compare returns early at the first
    different character, and that timing would let someone guess a token character by character.
    """
    presented = str(raw or '').strip()
    if not presented.startswith(TOKEN_PREFIX):
        return None
    digest = _digest_token(presented)
    for entry in _load_tokens():
        if not secrets.compare_digest(str(entry.get('hash') or ''), digest):
            continue
        if not _scope_allows(str(entry.get('scope')), path):
            return None
        entry['last_used_at'] = time.time()
        _save_tokens(_with_last_use(entry))
        return _without_hash(entry)
    return None


def _with_last_use(used):
    """The stored token list with `last_used_at` refreshed for `used` only."""
    every = _load_tokens()
    for entry in every:
        if entry.get('id') == used.get('id'):
            entry['last_used_at'] = used.get('last_used_at') or time.time()
    return every


# ---- Token guessing ----
# A token is 43 random characters, so blind guessing is hopeless; counting failures still makes a
# guessing run VISIBLE in the log instead of going on quietly for months.
_AUTH_FAIL = {}  # ip -> recent failure times
_AUTH_AUDIT = STATE_DIR / 'auth_audit.jsonl'
_FAIL_MAX = 10
_FAIL_WINDOW = 300
_BAN_SECONDS = 900


def token_ip_banned(ip: str) -> bool:
    failures = _AUTH_FAIL.get(str(ip or ''), [])
    if len(failures) < _FAIL_MAX:
        return False
    return time.time() - failures[-1] < _BAN_SECONDS


def note_token_failure(ip: str, presented: str = ''):
    address = str(ip or '')
    now = time.time()
    recent = [moment for moment in _AUTH_FAIL.get(address, []) if now - moment < _FAIL_WINDOW]
    recent.append(now)
    _AUTH_FAIL[address] = recent[-50:]
    # Only the prefix is logged, never the token: logs get attached to bug reports.
    line = {'ts': now, 'ip': address, 'prefix': str(presented or '')[:12], 'fails': len(recent)}
    with contextlib.suppress(Exception):
        with open(_AUTH_AUDIT, 'a', encoding='utf-8') as audit:
            audit.write(json.dumps(line, ensure_ascii=False) + '\n')


# ---- Setup code (retired) ----
# A public server with no admin once demanded a code printed only in the server log. First run now
# needs just a name and password, 2FA guards the account, and install.sh creates the admin from
# .env. What is left is removing an old code file at startup.
_SETUP_TOKEN_PATH = STATE_DIR / '.setup_token'


def clear_setup_token():
    with contextlib.suppress(Exception):
        _SETUP_TOKEN_PATH.unlink()


def _env_admin_user() -> str:
    return os.getenv('NAOTA_ADMIN_USER', 'admin').strip() or 'admin'


def _matches_salted(value, record) -> bool:
    """`value` hashed with record['salt'] equals record['hash'] (compared in constant time)."""
    digest = hash_password(value, str(record.get('salt') or ''))[0]
    return secrets.compare_digest(digest, str(record['hash']))


def _salted_marker(value, **extra) -> dict:
    salt = secrets.token_hex(16)
    return {**extra, 'hash': hash_password(value, salt)[0], 'salt': salt}


def _save_account(cfg, account) -> None:
    cfg['auth'] = account
    write_settings(cfg)


def provision_admin_from_env():
    """Apply NAOTA_ADMIN_PASSWORD (and optionally NAOTA_ADMIN_USER) at boot.

    - No admin yet: create it, which also closes /auth/setup (safest for a public deploy).
    - Admin present and the env value CHANGED since last applied: reset to it, keep 2FA, end the
      other sessions. This used to be ignored, so changing the password in a hosting panel and
      redeploying left "Wrong username or password" forever.
    - Env unchanged: nothing, so a password changed later in the dashboard survives reboots.

    `auth.env_applied` keeps a salted hash of the last applied value, never the value. It is
    compared with the env value as typed AND as cleaned: older versions hashed it with its
    surrounding whitespace, and treating that as a change reset accounts (and renamed them to
    "admin") on the first boot after an update. Returns "created", "reset" or "".
    """
    typed = os.getenv('NAOTA_ADMIN_PASSWORD', '')
    password = clean_password(typed)
    if not password:
        return ''
    user = _env_admin_user()
    settings = read_settings()
    account = dict(settings.get('auth') or {})
    marker = _salted_marker(password, username=user)
    if not account.get('password_hash'):
        digest, salt = hash_password(password)
        _save_account(
            settings,
            {
                **kept_totp(settings),
                'username': user,
                'password_hash': digest,
                'salt': salt,
                'env_applied': marker,
            },
        )
        return 'created'
    applied = account.get('env_applied')
    if not isinstance(applied, dict):
        applied = {}
    same_user = applied.get('username') == user
    if applied.get('hash'):
        if same_user and _matches_salted(password, applied):
            return ''
        if same_user and typed != password and _matches_salted(typed, applied):
            # The same env value, recorded with its whitespace by an older version: not a change
            # by the owner, never a reset. If the account still has exactly that password, store
            # it clean (the typed form keeps working via verify_password); a password set in the
            # dashboard since is kept. Username, 2FA and sessions stay untouched.
            current = {'hash': account.get('password_hash') or '', 'salt': account.get('salt')}
            if _matches_salted(typed, current):
                account['password_hash'], account['salt'] = hash_password(password)
            account['env_applied'] = marker
            _save_account(settings, account)
            return ''
    elif account.get('username') == user and verify_password(password, settings):
        # Upgrading from a version without the marker while the env already matches: just record
        # it, so a later dashboard change is not undone at the next boot.
        account['env_applied'] = marker
        _save_account(settings, account)
        return ''
    # Field by field: `auth` also holds 2FA, and replacing it whole would turn 2FA off.
    account['username'] = user
    account['password_hash'], account['salt'] = hash_password(password)
    account['env_applied'] = marker
    _save_account(settings, account)
    clear_sessions()
    return 'reset'


def restore_admin_from_env() -> str:
    """No account right now, yet NAOTA_ADMIN_PASSWORD is set: put the account back at once, 2FA kept.

    Boot already does this (provision_admin_from_env); this covers a password that disappears while
    Naota runs, so the account form is exposed only until the next page load instead of the next
    restart. Only for a password that went missing: after the owner turned login off on purpose
    (owner_known False) the account returns at the next boot as before. Returns "created" or ""."""
    if not clean_password(os.getenv('NAOTA_ADMIN_PASSWORD', '')):
        return ''
    with _SETTINGS_LOCK:
        if auth_enabled() or not owner_known():
            return ''
        outcome = provision_admin_from_env()
    if outcome != 'created':
        return outcome
    clear_sessions()
    _log_security_event(
        'env_account_created',
        user=_env_admin_user(),
        detail='account was missing; restored from environment',
        source='NAOTA_ADMIN_PASSWORD',
    )
    _warn(
        '[auth] The account was missing from settings.json; restored from NAOTA_ADMIN_PASSWORD '
        '(2FA kept).'
    )
    return outcome


def reset_2fa_from_env():
    """NAOTA_RESET_2FA=<any value> at boot switches 2FA off ONCE.

    For an owner locked out by 2FA someone else set up, whose only way back was a Python one-liner
    in a root shell: add the variable in the hosting panel, redeploy, sign in, remove it. A salted
    hash of the value is kept so a forgotten variable does not wipe the next 2FA; set a new value
    (a date, say) to use it again. "0", "false", "no", "off" and empty do nothing. Every other
    session is ended. Returns "reset", or "" when nothing was done."""
    value = str(os.getenv('NAOTA_RESET_2FA', '') or '').strip()
    if not value or value.lower() in _FALSY:
        return ''
    settings = read_settings()
    account = dict(settings.get('auth') or {})
    previous = account.get('reset_2fa_applied')
    if not isinstance(previous, dict):
        previous = {}
    if previous.get('hash') and _matches_salted(value, previous):
        return ''
    applied = _salted_marker(value)
    applied['ts'] = time.time()
    account['reset_2fa_applied'] = applied
    stored_totp = account.get('totp') if isinstance(account.get('totp'), dict) else {}
    was_on = totp_enabled(settings) or totp_hong(settings) or bool(stored_totp.get('enabled'))
    if was_on:
        account['totp'] = dict(_BLANK_TOTP, recovery=[])
    _save_account(settings, account)
    if not was_on:
        return ''
    clear_sessions()
    return 'reset'
