"""POST /batch: many dashboard reads in a single round trip (performance stage 2).

The owner reaches NAOTA through a Cloudflare tunnel, where each round trip costs 150 to 400 ms.
Measured at 250 ms, opening the app made about 32 reads, switching chat made 6, and most console
pages read in 3 to 5 waves, each waiting for the previous one because a module only asks once the
answer before it has drawn its piece of the page. Every read answers in under 10 ms, so the cost
was all waiting, none of it server time.

The dashboard (fetch-gop.js) learns which reads each moment makes (app start, a page, a chat
switch) and next time posts them together here. Each read is run through the app itself, with
every middleware and the auth guard applied under the caller's own cookie, all concurrently, and
each answer is streamed back the moment it is ready as one server-sent event:
`data: {"p": path, "s": status, "t": type, "b": body}`. A slow read never delays the fast ones,
and a read that never shows up in the stream is simply asked again by the page.

Only plain reads matching ALLOWED_PATHS run: nothing with a side effect
(web_security.SIDE_EFFECT_GET), no forced refresh, no streams or files, and never /batch itself."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re

import httpx
from fastapi.responses import JSONResponse, StreamingResponse

import web_security

BATCH_MAX = 40
PATH_MAX = 600
# Applied with asyncio.wait_for inside the stream. httpx's own timeout never fires over
# ASGITransport (there is no network I/O to time), so a read that hung used to keep the whole batch
# open and its page waiting.
SUB_TIMEOUT_S = 10.0

# Must match BATCH_RE in dashboard/fetch-gop.js; tests/python/test_read_batch.py compares the two.
_PATH_LIST = """settings
config
brains
agents
agents/get
agents/unread
agents/jobs/counts
agents/[^/?]+/pulse
skills
workflows
plugins
tools/optional
packs
logins
share/list
webhooks
webhooks/health
connect/catalog
connect/health
github/status
github/icons
github/session/[^/?]+
coding/session/[^/?]+
messenger/setup
threads/setup
(telegram|whatsapp|zalo-bot|discord|slack|lark)/status
claude/status
autostart
domain/status
remote-access/status
auth/status
auth/tokens
ui/order
pet/menu
voice/ear
voice/call
vault/check
files/list
files/md-hong
graph
projects
sessions
sessions/[0-9a-z]{8,64}
sessions/[0-9a-z]{8,64}/meta
background
chat/route
inbox
notifications
notifications/read
resonance/agents
resonance/goals
teams
learn/config
learn/metrics
learn/review
learn/log
auto-learning
backup/status
incidents
kanban
loops/log
my-tasks
my-tasks/calendar
reminders
schedules/this-machine
tasks/bots
viec/all
watch
channels/accounts
conversations
usage/insights
usage/summary
usage/theo-gio
usage/tong-quan
runtime/muc
cache-keepwarm
plan-limits"""
ALLOWED_PATHS = tuple(_PATH_LIST.split())
_ALLOWED = re.compile('^/(%s)(\\?[^#]*)?$' % '|'.join(ALLOWED_PATHS))
_REFRESH = re.compile('(^|[?&])(refresh|nocache)=(1|true)(&|$)', re.IGNORECASE)

# What makes a sub-read the caller's own: who they are (cookie, API token), their language and the
# address they see. Behind Caddy or any reverse proxy the app itself runs on plain http, so without
# X-Forwarded-Proto/Host a batched /messenger/setup or /threads/setup built http:// links, reported
# "not over HTTPS" and locked the Facebook sign-in button. Those two only shape public URLs
# (web_security.external_base), never identity; X-Forwarded-For is still not passed on.
_FORWARD = (
    'cookie',
    'authorization',
    'accept-language',
    'user-agent',
    'x-forwarded-proto',
    'x-forwarded-host',
)


def allowed(path) -> bool:
    """Whether the batch may run `path`: a listed plain read, not forced fresh, inside the app."""
    text = path if isinstance(path, str) else ''
    escapes = any(mark in text for mark in ('..', '\\', '#'))
    route, _, query = text.partition('?')
    return (
        0 < len(text) <= PATH_MAX
        and not escapes
        and _ALLOWED.match(text) is not None
        and route not in web_security.SIDE_EFFECT_GET
        and _REFRESH.search(query) is None
    )


def clean_paths(raw) -> list:
    """The first BATCH_MAX entries of `raw` that may run, duplicates dropped, order kept."""
    chosen: list = []
    for candidate in raw[:BATCH_MAX] if isinstance(raw, list) else []:
        if candidate not in chosen and allowed(candidate):
            chosen.append(candidate)
    return chosen


def event(item: dict) -> str:
    """One server-sent event carrying `item` as JSON."""
    return f'data: {json.dumps(item, ensure_ascii=False)}\n\n'


def _caller_headers(request) -> dict:
    kept = {name: value for name, value in request.headers.items() if name.lower() in _FORWARD}
    kept['accept-encoding'] = 'identity'
    return kept


async def _fetch(sub, path):
    """One sub-read as a stream item, or None when it failed or ran past SUB_TIMEOUT_S."""
    reply = None
    with contextlib.suppress(Exception):  # left out of the stream; the page asks again
        reply = await asyncio.wait_for(sub.get(path), SUB_TIMEOUT_S)
    if reply is None:
        return reply
    kind = reply.headers.get('content-type', '')
    return {'p': path, 's': reply.status_code, 't': kind, 'b': reply.text}


async def _run_all(app, paths, base, headers, client):
    """Run every read concurrently and yield an event for each one as soon as it finishes."""
    session = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=client, raise_app_exceptions=False),
        base_url=base,
        headers=headers,
        timeout=SUB_TIMEOUT_S,
    )
    async with session as sub:
        pending = [asyncio.ensure_future(_fetch(sub, path)) for path in paths]
        try:
            for finished in asyncio.as_completed(pending):
                item = await finished
                if item:
                    yield event(item)
        finally:
            for task in pending:
                task.cancel()


async def _nothing():
    """An empty event stream, for a batch left with no runnable read."""
    for chunk in ():
        yield chunk


async def handle(app, request):
    """POST /batch {"paths": [...]}: a text/event-stream with one event per read, in finish order."""
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - not JSON, so there is nothing to run
        return JSONResponse({'error': 'bad request'}, status_code=400)
    paths = clean_paths(payload.get('paths') if isinstance(payload, dict) else None)
    origin = '%s://%s' % (request.url.scheme, request.headers.get('host') or 'localhost')
    peer = request.client
    client = (peer.host, peer.port) if peer else ('127.0.0.1', 0)
    headers = _caller_headers(request)

    body = _run_all(app, paths, origin, headers, client) if paths else _nothing()
    return StreamingResponse(
        body,
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )
