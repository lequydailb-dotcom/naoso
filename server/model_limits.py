"""Suggested rate limits per provider and model, used to fill in quota profiles for the canary.

Why it exists: the adaptive runtime was built to rescue models throttled on tokens per minute, yet
it refuses to act when it does not know the limit. `quota_profiles` starts empty, so every task fell
back to the legacy path, and the machinery meant to save Groq did nothing on Groq because nobody had
told it Groq's numbers. Before this module the only way to declare them was typing three levels of
nested JSON into settings.json by hand.

Rules to read before adding an entry:

- These are suggestions, not facts. The real limit depends on each account's plan and the provider
  can change it at any time. Every entry carries `verify: True`, and the interface must present the
  numbers as something to check, never as known for sure.
- Nothing here goes into the config's `_DEFAULT`. The operator is meant to declare limits on
  purpose; this module only shortens that step, it does not take it for them.
- Missing beats wrong. A provider without an entry gets an empty answer and the operator fills it
  in. An invented number higher than reality is worse than none, because admission then lets
  through exactly the request it should have stopped.

Each entry must have the shape `CanaryPolicy.from_settings` understands (see
`fast_path_runtime.QuotaRule`). One misspelt field makes the rule vanish silently, leaving a
non-empty `quota_profiles` that yields zero rules; a test guards against that.
"""

from __future__ import annotations

import fnmatch

_GROQ_SOURCE = 'Tài liệu rate limit công khai của Groq, tra ngày 2026-08-02'


def _groq_free_tier(entry_id: str, pattern: str, tokens_per_minute: int, note: str = '') -> dict:
    """One entry for Groq's free on_demand plan; the models differ only in pattern and TPM."""
    entry = {
        'id': entry_id,
        'provider': 'groq',
        'model_pattern': pattern,
        'rolling_tpm': tokens_per_minute,
        'context_window': 131072,
        # Room kept for the answer. Generous on purpose: when it is too small, the request breaks
        # the limit exactly when the model answers at length, the hardest moment to reproduce.
        'reserved_output_tokens': 2000,
        'window_seconds': 60,
    }
    if note:
        entry['note'] = note
    entry['source'] = _GROQ_SOURCE
    entry['verify'] = True
    return entry


# Taken from each provider's public rate limit documentation, with the date it was looked up, so
# the next reader knows how old a number is.
KNOWN_LIMITS: tuple[dict, ...] = (
    _groq_free_tier(
        'groq-free-llama-3.3-70b',
        'llama-3.3-70b*',
        12000,
        'Groq gói on_demand miễn phí. Chính hạn mức đã chặn Naota ở 21.446 token.',
    ),
    _groq_free_tier(
        'groq-free-qwen3-32b',
        'qwen3-32b*',
        6000,
        'Model nhỏ hơn KHÔNG có nghĩa hạn mức rộng hơn - TPM và cửa sổ ngữ cảnh là '
        'hai giới hạn khác nhau.',
    ),
    _groq_free_tier('groq-free-gpt-oss-120b', '*gpt-oss-120b*', 8000),
)

# Fields of an entry that CanaryPolicy reads as numbers.
_NUMERIC_FIELDS = ('rolling_tpm', 'context_window', 'reserved_output_tokens')


def _normalized(name) -> str:
    return (name or '').strip().lower()


def suggest_profiles(provider: str, model: str = '') -> list[dict]:
    """Copies of the entries for this provider, narrowed to the model when one is given.

    An empty list is not an error. It means nobody has looked up this provider's limits yet, so
    the operator declares them, which is the right state for every unknown provider."""
    wanted = _normalized(provider)
    if not wanted:
        return []
    matches = []
    for entry in KNOWN_LIMITS:
        if entry['provider'] != wanted:
            continue
        if model:
            model_name = str(model).strip().lower()
            if not fnmatch.fnmatch(model_name, entry['model_pattern'].lower()):
                continue
        matches.append(dict(entry))
    return matches


def as_quota_profile(item: dict) -> dict:
    """Keep only the fields `CanaryPolicy.from_settings` reads.

    `note`, `source` and `verify` are written for people, not for the config. Copied along, they
    would land in settings.json and later look like settings that do something."""
    profile = {key: item[key] for key in ('id', 'provider', 'model_pattern')}
    for key in _NUMERIC_FIELDS:
        profile[key] = int(item[key])
    profile['window_seconds'] = int(item.get('window_seconds') or 60)
    return profile


def known_providers() -> list[str]:
    return sorted({entry['provider'] for entry in KNOWN_LIMITS})


def _highest_tpm(entries) -> int:
    return max((int(entry['rolling_tpm']) for entry in entries), default=0)


def fits_within(provider: str, model: str, needed_tokens: int) -> bool | None:
    """Can this provider and model take `needed_tokens` within one TPM window?

    None means unknown (no entry matches), which is not the same as False: an unknown limit
    supports neither blocking nor letting through."""
    matches = suggest_profiles(provider, model)
    if not matches:
        return None
    # With several matches the most generous one wins: an account's real limit can only be at or
    # above the public number of the lowest plan.
    return _highest_tpm(matches) >= max(0, int(needed_tokens or 0))


def blocked_hint(provider: str, model: str, needed_tokens: int, configured_providers=()) -> str:
    """What to tell the user when a request is stopped by a rate limit, with a way out.

    Only providers the user has configured, and that are not known to be throttled at this size,
    are suggested. Nothing they lack is advertised, and nothing is promised: all we know is that
    no evidence says the other provider would block."""
    needed = f'{int(needed_tokens):,}'
    limit = _highest_tpm(suggest_profiles(provider, model))
    if limit:
        first = (
            f'Lượt này cần khoảng {needed} token, '
            f'trong khi {provider} giới hạn {limit:,} token mỗi phút.'
        )
    else:
        first = f'Lượt này cần khoảng {needed} token, vượt hạn mức đã khai cho {provider}.'
    sentences = [first]
    current = _normalized(provider)
    alternatives = []
    for candidate in configured_providers or ():
        if str(candidate).strip().lower() == current:
            continue
        if fits_within(str(candidate), '', needed_tokens) is False:
            continue
        alternatives.append(candidate)
    if alternatives:
        names = ', '.join(sorted(set(alternatives)))
        sentences.append(f'Có thể đổi sang {names} (chưa ghi nhận bị siết ở mức này).')
    sentences.append('Hoặc rút gọn yêu cầu, hoặc chờ hết cửa sổ một phút.')
    return ' '.join(sentences)


# Plain names for the engines that run on a subscription plan.
SUBSCRIPTION_LABEL = {
    'claude-code': 'gói Claude (Claude Code)',
    'codex': 'gói ChatGPT (Codex)',
    'antigravity-cli': 'gói Google (Antigravity CLI)',
    'grok-cli': 'gói xAI (SuperGrok / X Premium+)',
}


def _reset_sentence(reset: float, now: float, provider_words: str) -> str:
    """When the plan can be used again, in the owner's time zone, plus the provider's own words."""
    from datetime import datetime

    import localefmt

    seconds_left = int(reset - now)
    hours, minutes = seconds_left // 3600, (seconds_left % 3600) // 60
    wait = f'{hours} giờ {minutes} phút' if hours else f'{minutes} phút'
    # Settings decide the time zone, not the machine clock: a VPS usually runs on UTC. When the
    # reset falls on another day the date is shown, so 00:20 is not mistaken for today.
    zone = localefmt.tz()
    reset_at = datetime.fromtimestamp(reset, zone)
    if reset_at.date() == datetime.fromtimestamp(now, zone).date():
        clock = reset_at.strftime('%H:%M')
    else:
        clock = reset_at.strftime('%H:%M ngày %d/%m')
    # The provider's wording keeps its own time zone ("resets 1:50am (Asia/Bangkok)"), which the
    # local clock above has converted away, so it is quoted as well.
    quoted = f', nhà cung cấp nói: {provider_words}' if provider_words else ''
    return f'Khoảng {wait} nữa mới lại dùng được (tầm {clock}{quoted}).'


def subscription_blocked_hint(limit, configured_providers=(), now=None) -> str:
    """What to tell the user when a subscription plan has run out of uses, with a way out.

    This is a different problem from `blocked_hint`: the prompt is not too large. A subscription
    window counts uses per hour, so a shorter question changes nothing and suggesting one would
    send the user the wrong way. The only real ways out are waiting for the reset or switching to
    another brain.

    When the reset time is unknown, say so. A made-up hour that rounds the sentence off leaves the
    user waiting for the wrong moment.
    """
    import time as _time

    label = SUBSCRIPTION_LABEL.get(getattr(limit, 'engine', '') or '', 'gói thuê bao đang dùng')
    scope = getattr(limit, 'scope', '') or ''
    if scope:
        sentences = [f'Hết lượt {label} trong cửa sổ {scope}.']
    else:
        sentences = [f'Hết lượt {label}.']

    reset = float(getattr(limit, 'reset_epoch', 0) or 0)
    moment = _time.time() if now is None else float(now)
    if reset > moment:
        provider_words = str(getattr(limit, 'reset_text', '') or '')
        sentences.append(_reset_sentence(reset, moment, provider_words))
    elif getattr(limit, 'reset_text', ''):
        sentences.append(f'Nhà cung cấp nói: {limit.reset_text}.')
    else:
        sentences.append('Nhà cung cấp không nói lúc nào reset, nên Naota cũng chưa biết.')

    others = sorted({str(name) for name in (configured_providers or ()) if str(name).strip()})
    if others:
        sentences.append(
            'Đang chờ thì đổi tạm sang '
            + ', '.join(others)
            + ' ở trang Models - hội thoại giữ nguyên.'
        )
    else:
        sentences.append(
            'Chưa đấu bộ não nào khác để chạy tạm; thêm một API key ở trang Models '
            'là những lúc thế này vẫn làm việc được.'
        )
    sentences.append(
        'Rút gọn câu hỏi KHÔNG giúp gì ở đây - hạn mức này đếm lượt dùng theo giờ, '
        'không đếm độ dài.'
    )
    return ' '.join(sentences)
