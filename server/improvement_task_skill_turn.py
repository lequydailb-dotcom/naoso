"""The opt-in owner of a task skill snapshot for one ordinary Dashboard API turn.

It holds no native, HTTP or activation authority. A turn object is single use: `start` opens and
binds at most one scope, `close` ends it and makes any later `start` fail."""

import asyncio
import contextlib
import contextvars
import dataclasses


def _snapshot_policy(settings):
    runtime = settings.get('context_runtime') if type(settings) is dict else None
    return runtime.get('task_skill_snapshot') if type(runtime) is dict else None


def _applies(settings, provider_kind, tool_provider, hub_enabled, api_key) -> bool:
    """Only an API engine with the tool provider and hub on, a key, and the policy enabled."""
    policy = _snapshot_policy(settings)
    if type(policy) is not dict or policy.get('enabled') is not True:
        return False
    if provider_kind != 'api' or not api_key:
        return False
    return tool_provider is True and hub_enabled is True


async def _settled(pending):
    """Wait for the capture future, absorbing any number of cancellations until it finishes.

    Returns (outcome, last cancellation or None). The capture thread may already have opened a
    scope by the time Stop arrives, so ownership is kept until it really settles."""
    interrupted = None
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError as stop:
            interrupted = stop
    return pending.result(), interrupted


def _as_outcome(call):
    """Run `call` in the worker thread and hand back (result, None) or (None, failure): the
    outcome travels as data, never as a raise."""
    try:
        result = call()
    except BaseException as failure:
        return None, failure
    return result, None


@dataclasses.dataclass(eq=False)
class TaskSkillTurn:
    _owner: object = dataclasses.field(default=None, init=False)
    _binding: object = dataclasses.field(default=None, init=False)
    _finished: bool = dataclasses.field(default=False, init=False)
    _starting: bool = dataclasses.field(default=False, init=False)

    async def start(
        self,
        settings,
        *,
        provider_kind,
        tool_provider,
        hub_enabled,
        api_key,
        root,
        turn_token,
        runtime,
        trace,
        assets_factory,
    ):
        if not _applies(settings, provider_kind, tool_provider, hub_enabled, api_key):
            return None
        in_use = self._finished or self._starting or self._owner is not None
        if in_use:
            raise RuntimeError('task_skill_lifecycle_already_used')
        # The default, off and native paths above never import the core, open M0 or scan.
        from improvement_task_skill_scope import TaskSkillScope, bind
        from resonance_store import Principal

        self._starting = True

        def open_scope():
            return TaskSkillScope.open(
                assets_factory(),
                Principal('owner', 'owner', str(root)),
                turn_token=turn_token,
                runtime=runtime,
                trace=trace,
            )

        # A private executor future has no asyncio Task of its own to cancel. Because its outcome
        # is data, a capture exception arriving late cannot take the place of Stop.
        pending = asyncio.get_running_loop().run_in_executor(
            None, contextvars.copy_context().run, _as_outcome, open_scope
        )
        with contextlib.ExitStack() as cleanup:
            cleanup.callback(setattr, self, '_starting', False)
            (scope, failure), interrupted = await _settled(pending)
            if interrupted is not None or self._finished:
                # Stopped or closed meanwhile: whatever capture opened is closed, never kept.
                if scope is not None:
                    cleanup.callback(scope.close)
                raise interrupted or RuntimeError('task_skill_lifecycle_closed')
            if failure is not None:
                raise failure
            self._adopt(scope, bind)
            return self._owner

    def _adopt(self, scope, bind):
        # Bind on the event loop, not in the capture thread.
        with contextlib.ExitStack() as undo:
            undo.callback(scope.close)  # only runs if bind raises
            binding = bind(scope)
            undo.pop_all()
        self._owner = scope
        self._binding = binding

    def close(self):
        self._finished = True
        if self._owner is not None:
            # Copied contexts keep a dead owner; they never fall back to another one.
            self._owner.close()
        binding = self._binding
        if binding is not None:
            from improvement_task_skill_scope import reset

            self._binding = None
            reset(binding)
