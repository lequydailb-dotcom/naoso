"""Webhook routes registered at start-up without loading the webhook platform itself.

``import main`` has to stay light (tests/python/test_khoi_dong_nhe.py). The webhook platform is seven modules and
22 FastAPI routes, roughly 10 ms on every start, measured by a check that already runs near its limit. So each
webhook route is registered here as a plain Starlette route whose endpoint imports ``webhook_triggers``, builds the
feature once and passes the request to the real handler. The platform is built at the server's startup event (its
worker starts there in any case), or by the first webhook request if that arrives sooner, so in practice nobody
waits.

ROUTES has to match the feature's own routes in order and name; ``test_webhook_spec_review`` compares the two.
"""

from __future__ import annotations

import threading
from typing import Any

ROUTES = (
    ('/hooks/{hook_id}', 'POST', 'hooks_receive'),
    ('/webhooks', 'GET', 'webhooks_list'),
    ('/webhooks', 'POST', 'webhooks_create'),
    ('/webhooks/update', 'POST', 'webhooks_update'),
    ('/webhooks/pause', 'POST', 'webhooks_pause'),
    ('/webhooks/rotate', 'POST', 'webhooks_rotate'),
    ('/webhooks/delete', 'POST', 'webhooks_delete'),
    ('/webhooks/test', 'POST', 'webhooks_test'),
    ('/webhooks/events', 'GET', 'webhooks_events'),
    ('/webhooks/events/export', 'GET', 'webhooks_events_export'),
    ('/webhooks/health', 'GET', 'webhooks_health'),
    ('/webhooks/audit', 'GET', 'webhooks_audit'),
    ('/webhooks/events/{event_id}', 'GET', 'webhooks_event'),
    ('/webhooks/simulate', 'POST', 'webhooks_simulate'),
    ('/webhooks/events/retry', 'POST', 'webhooks_event_retry'),
    ('/webhooks/events/replay', 'POST', 'webhooks_event_replay'),
    ('/webhooks/events/delete', 'POST', 'webhooks_event_delete'),
    ('/webhooks/events/close_failed', 'POST', 'webhooks_events_close_failed'),
    ('/webhooks/events/retry_blocked', 'POST', 'webhooks_events_retry_blocked'),
    ('/webhooks/events/approve', 'POST', 'webhooks_event_approve'),
    ('/webhooks/secrets/rotate', 'POST', 'webhooks_secrets_rotate'),
    ('/webhooks/events/resolve', 'POST', 'webhooks_event_resolve'),
    ('/webhooks/tools', 'GET', 'webhooks_tools'),
    ('/webhooks/tool_try', 'POST', 'webhooks_tool_try'),
)


class _Deps:
    """Stand-in for ``feature.deps``. Values assigned before the platform loads (main sets ``incident_hook``) are
    kept and copied onto the real deps once it exists; afterwards reads and writes go straight to the real deps."""

    def __init__(self, owner: 'LazyWebhooks'):
        object.__setattr__(self, '_owner', owner)
        object.__setattr__(self, '_pending', {})

    def __setattr__(self, name: str, value: Any) -> None:
        real = self._owner._feat
        if real is None:
            self._pending[name] = value
            return
        setattr(real.deps, name, value)

    def __getattr__(self, name: str) -> Any:
        real = self._owner._feat
        if real is not None:
            return getattr(real.deps, name)
        if name in self._pending:
            return self._pending[name]
        return self._owner._kwargs.get(name)


class LazyWebhooks:
    def __init__(self, kwargs: dict):
        self._kwargs = dict(kwargs)
        self._feat = None
        self._endpoints: dict = {}
        self._build_lock = threading.Lock()
        self.deps = _Deps(self)

    def _build(self):
        import webhook_triggers

        feature = webhook_triggers.WebhookFeature(webhook_triggers.WebhookDeps(**self._kwargs))
        for name, value in self.deps._pending.items():
            setattr(feature.deps, name, value)
        self._endpoints = {route.name: route.endpoint for route in feature.router.routes}
        return feature

    def get(self):
        """The real WebhookFeature, built exactly once even when a request and the startup event race for it."""
        if self._feat is not None:
            return self._feat
        with self._build_lock:
            if self._feat is None:
                self._feat = self._build()
        return self._feat

    def __getattr__(self, name: str) -> Any:
        # everything else (store(), start(), ...) belongs to the real feature
        return getattr(self.get(), name)

    async def call(self, name: str, request):
        import inspect

        from fastapi.encoders import jsonable_encoder
        from starlette.responses import JSONResponse, Response

        self.get()
        handler = self._endpoints[name]
        takes_request = bool(inspect.signature(handler).parameters)
        result = await (handler(request) if takes_request else handler())
        if isinstance(result, Response):
            return result
        return JSONResponse(jsonable_encoder(result))


def _route_endpoint(lazy: LazyWebhooks, name: str, method: str):
    async def endpoint(request):
        # Starlette answers HEAD on GET routes by itself. The real routes never did, and a HEAD on a raw view or an
        # export would write an audit row for nothing.
        if request.method == method:
            return await lazy.call(name, request)
        from starlette.responses import Response

        return Response(status_code=405, headers={'allow': method})

    endpoint.__name__ = name
    return endpoint


def register(app, deps_kwargs: dict) -> LazyWebhooks:
    """Add the plain routes now and build the platform at startup. ``deps_kwargs`` are WebhookDeps' fields."""
    from starlette.routing import Route

    lazy = LazyWebhooks(deps_kwargs)
    for path, method, name in ROUTES:
        route = Route(
            path,
            _route_endpoint(lazy, name, method),
            methods=[method],
            name=name,
            include_in_schema=False,
        )
        app.router.routes.append(route)

    @app.on_event('startup')
    async def _webhooks_start():
        lazy.get().start()

    @app.on_event('shutdown')
    async def _webhooks_stop():
        real = lazy._feat
        if real is not None and real._sweeper:
            real._sweeper.cancel()

    return lazy
