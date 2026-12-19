"""
A "too large" error that is about tokens or a rate limit is not a photo that is too heavy.

Since 1.151.0 a turn with a photo that the provider rejects for its SIZE is retried once with smaller photos. A 413 names
a size but not which one: Groq answers a request over its tokens-per-minute budget with "413 Request too large ... (TPM)",
and a context overflow can say "exceeds the available context size". A smaller photo fixes neither, so the retry only
spent one more request and hit the same per-minute wall before the customer bot fell back.

Pinned here:
  1. Token-cap, context and throttle wordings are not size errors.
  2. A byte quantity or a body-too-large phrase keeps it a size error even with token or throttle words alongside.
  3. The wordings 1.151.0 already took as size errors still are, and the non-size ones still are not.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-sizecap-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import vision_input  # noqa: E402

fails = []


def check(name, cond, them=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(them) + ']') if them and not cond else '')
    )
    if not cond:
        fails.append(name)


# 1. Over a token or rate limit: a smaller photo does not help
for err in (
    'Groq 413: Request too large for model `meta-llama/llama-4-scout-17b-16e-instruct` in organization `org_x` service '
    'tier `on_demand` on tokens per minute (TPM): Limit 30000, Requested 45120, please reduce your message size and try again.',
    'Groq 413: Request too large on tokens per minute (TPM): Limit 6000, Requested 9200',
    'Ollama 400: the request exceeds the available context size, try increasing it',
    'OpenRouter 413: Payload size exceeds the token limit of 8192',
    'OpenAI 413: Request too large: too many tokens in the prompt',
    'Gemini 400: The input exceeds the maximum context window of this model',
    'Proxy 413: Request too large, rate limit reached, try again in 20s',
):
    check(f'token or rate cap is not a size error: {err[:60]}', not vision_input.is_size_error(err))

# 2. Bytes named, or the body itself too large: still a size error
for err in (
    'Proxy 413: Max body size is 20MB (about 1,000,000 tokens)',
    'OpenAI 413: Request Entity Too Large. Rate limit, try again in a few minutes',
    'Gemini 400: The message size (31457280 bytes) exceeds 30.000MB limit.',
    'NIM 400: Please make sure your payload is below 26214400 bytes in size',
    'Anthropic 413: Request exceeds the maximum size',
):
    check(f'byte cap stays a size error: {err[:60]}', vision_input.is_size_error(err))

# 3. What 1.151.0 decided is unchanged
for err in (
    'Anthropic 413: request_too_large',
    'Anthropic 400: messages.0.content.1.image.source.base64: image exceeds 5 MB maximum: 6291456 bytes > 5242880 bytes',
    'OpenAI 400: image_too_large',
    'Groq 413: Request too large for model',
):
    check(f'still a size error: {err[:60]}', vision_input.is_size_error(err))
for err in (
    'Groq 400: image input is not supported for this model',
    'OpenAI 400: Invalid content type. image_url is only supported by certain models.',
    'Anthropic 529: Overloaded',
    "OpenAI 400: This model's maximum context length is 128000 tokens",
    '',
    None,
):
    check(f'still not a size error: {str(err)[:60]}', not vision_input.is_size_error(err))

if fails:
    print(f'\n{len(fails)} FAILED')
    sys.exit(1)
print('\nAll passed')
