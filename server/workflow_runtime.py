"""Run a workflow as a checkpointed graph so a crashed task can pick up where it stopped.

The old runner already knew how to feed one prompt into the next. What it lacked was
memory: when the process died, a Kanban task started again from the first step, even
if an earlier step had already written something outside. This module keeps the same
engine, the same prompts and the same dashboard events, and adds a saved state after
every batch of nodes.

Rules this module never bends:

* A node marked COMPLETED in the saved state keeps its output and is not run again.
  For nodes that write, getting this wrong means doing the outside action twice.
* A write node (or a `wait_user` node) never runs on its own. A background run has
  nobody to ask, so it parks in WAITING_USER and hands the decision to the owner.
* A nested workflow call must name the exact revision it expects. Without that pin a
  resume could silently run a different child graph.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from hashlib import sha256
from collections.abc import Awaitable, Callable
from typing import Any, Optional

import context_runtime
import secrets_store
import workflow_graph
from workflow_graph import WorkflowGraph, WorkflowNode

WORKFLOW_POLICY_VERSION = 'workflow-graph-canary-v1'
STATE_SCHEMA_VERSION = 'workflow-state-v1'

# Runs one prompt node: gets the node and its filled-in prompt, returns a result dict.
NodeExecutor = Callable[[WorkflowNode, str], Awaitable[dict]]
# Runs one capability node; the flag says whether the owner approved this exact node.
CapabilityRunner = Callable[[WorkflowNode, bool], Awaitable[dict]]
GraphLoader = Callable[[str], Optional[WorkflowGraph]]

# Letters for approval codes: no 0/O or 1/I so a code read aloud is not misheard.
_CODE_LETTERS = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
_CODE_LENGTH = 6


def _as_int(raw: Any, fallback: int) -> int:
    """Best effort int(); anything unparsable becomes the fallback."""
    try:
        return int(raw)
    except (TypeError, ValueError, OverflowError):
        return int(fallback)


def _clamp(value, low, high):
    return max(low, min(value, high))


def _digest(value: Any) -> str:
    canonical = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(',', ':'),
        default=str,
    )
    return sha256(canonical.encode('utf-8', errors='replace')).hexdigest()


def _pending_code(task_id: str, node: WorkflowNode) -> str:
    """Derive the approval code from the task, the node and its arguments.

    Being derived (not random) means the same intent gets the same code after a
    restart, and an approval given for one node cannot be replayed on another.
    """
    fingerprint = _digest(
        {
            'arguments': node.arguments,
            'capability': node.capability_name or node.capability_id,
            'node': node.id,
            'task': str(task_id or ''),
        }
    )
    number = int(fingerprint[:16], 16)
    base = len(_CODE_LETTERS)
    letters = []
    while len(letters) < _CODE_LENGTH:
        number, digit = divmod(number, base)
        letters.append(_CODE_LETTERS[digit])
    return ''.join(letters)


def _trace_task(trace) -> str:
    return getattr(trace, 'task_id', '')


def _node_error(code: str) -> dict:
    """What one node run reports when it could not produce a result."""
    return {'status': 'FAILED', 'output': '', 'error': code}


def _early_failure(reason: str, task_id: str) -> WorkflowRunResult:
    return WorkflowRunResult('FAILED', stop_reason=reason, task_id=task_id)


def _failed_entry(error: str) -> dict:
    return {'status': 'FAILED', 'output': '', 'error': error, 'attempts': 0, 'verified': None}


@dataclass(frozen=True)
class WorkflowPolicy:
    mode: str  # 'off', 'canary' or 'on'
    allocation_basis_points: int  # share of sessions admitted, out of 10 000
    salt: str  # mixed into the session hash that picks the bucket
    allowed_slugs: tuple[str, ...]  # only these workflows may take the graph path
    max_nodes: int  # bigger graphs fall back to the legacy runner
    max_parallel: int  # nodes started together inside one layer
    node_timeout_seconds: float  # per node, clamped to 5..1800
    max_nesting_depth: int  # how deep workflow_call may nest
    allow_write_nodes: bool  # whether a graph with write nodes may start at all
    version: str  # recorded with each pinned task

    @classmethod
    def from_settings(cls, settings: dict) -> 'WorkflowPolicy':
        section = (settings or {}).get('context_runtime') or {}
        if not isinstance(section, dict):
            section = {}
        cfg = section.get('workflow_canary')
        if not isinstance(cfg, dict):
            cfg = {}

        slugs = []
        for item in cfg.get('allowed_slugs') or []:
            cleaned = str(item).strip()
            if cleaned:
                slugs.append(cleaned)

        timeout = float(_as_int(cfg.get('node_timeout_seconds'), 300))
        return cls(
            mode=str(cfg.get('mode', section.get('mode', 'off'))).casefold(),
            allocation_basis_points=_clamp(
                _as_int(cfg.get('allocation_basis_points'), 0), 0, 10_000
            ),
            salt=str(cfg.get('salt') or WORKFLOW_POLICY_VERSION),
            # An empty allowlist admits nothing, same as the earlier canaries.
            allowed_slugs=tuple(slugs),
            max_nodes=_clamp(_as_int(cfg.get('max_nodes'), 24), 1, workflow_graph.MAX_NODES),
            max_parallel=_clamp(
                _as_int(cfg.get('max_parallel'), 3), 1, workflow_graph.MAX_PARALLEL_WIDTH
            ),
            node_timeout_seconds=_clamp(timeout, 5.0, 1800.0),
            max_nesting_depth=_clamp(
                _as_int(cfg.get('max_nesting_depth'), 1), 0, workflow_graph.MAX_NESTING_DEPTH
            ),
            # Write nodes always stop and ask. This flag only decides whether a graph
            # containing them may start at all.
            allow_write_nodes=bool(cfg.get('allow_write_nodes', False)),
            version=str(cfg.get('policy_version') or WORKFLOW_POLICY_VERSION)[:120],
        )

    def admits(self, slug: str, session_id: str) -> tuple[bool, int, str]:
        from fast_path_runtime import stable_bucket

        bucket = stable_bucket(session_id, self.salt)
        if self.mode not in ('canary', 'on'):
            verdict = 'mode_not_canary'
        elif bucket >= self.allocation_basis_points:
            verdict = 'outside_allocation'
        elif slug not in self.allowed_slugs:
            verdict = 'workflow_not_allowlisted'
        else:
            return True, bucket, 'admitted'
        return False, bucket, verdict


@dataclass(frozen=True)
class WorkflowAdmission:
    action: str  # 'execute' runs the graph path, 'legacy' keeps the old runner
    reason: str  # short machine code explaining the decision
    graph: WorkflowGraph | None = None
    bucket: Optional[int] = None
    policy_version: str = WORKFLOW_POLICY_VERSION
    message: str = ''


@dataclass
class WorkflowRunResult:
    status: str  # COMPLETED, FAILED or WAITING_USER
    output: str = ''
    stop_reason: str = ''
    task_id: str = ''
    completed_nodes: tuple[str, ...] = ()  # ran during this call
    reused_nodes: tuple[str, ...] = ()  # finished earlier and taken from the checkpoint
    pending_node_id: str = ''
    events: list[dict] = field(default_factory=list)  # every event emitted, in order


class WorkflowCanary:
    """Execute a `WorkflowGraph`, saving state after each batch so resume skips done work."""

    def __init__(
        self,
        runtime: context_runtime.ObserveRuntime,
        settings_reader: Callable[[], dict],
        graph_loader: GraphLoader | None = None,
        state_encryptor: Callable[[str], str] | None = None,
        state_decryptor: Callable[[str], str] | None = None,
    ):
        self.runtime = runtime
        self.settings_reader = settings_reader
        self.graph_loader = graph_loader
        self.state_encryptor = state_encryptor or secrets_store.encrypt_required
        self.state_decryptor = state_decryptor or secrets_store.decrypt

    def policy(self) -> WorkflowPolicy:
        try:
            current = self.settings_reader() or {}
            return WorkflowPolicy.from_settings(current)
        except Exception:
            return WorkflowPolicy.from_settings({})

    # Admission -------------------------------------------------------------------

    def prepare(self, trace, graph: WorkflowGraph, session_id: str) -> WorkflowAdmission:
        policy = self.policy()
        version = policy.version
        if not trace:
            return WorkflowAdmission('legacy', 'trace_unavailable', policy_version=version)

        ok, bucket, reason = policy.admits(graph.slug, session_id)
        if ok:
            if len(graph.nodes) > policy.max_nodes:
                reason = 'graph_too_large'
            elif graph.write_node_ids and not policy.allow_write_nodes:
                reason = 'write_nodes_not_enabled'
            else:
                pinned = self.runtime.pin_execution_path(
                    trace, 'workflow', bucket, version, 'workflow_admission'
                )
                if pinned == 'workflow':
                    return WorkflowAdmission('execute', 'admitted', graph, bucket, version)
                reason = 'task_already_pinned'
        return WorkflowAdmission('legacy', reason, bucket=bucket, policy_version=version)

    # Saved state -----------------------------------------------------------------

    def _fresh_state(
        self, graph: WorkflowGraph, input_text: str, session_id: str, depth: int = 0
    ) -> dict:
        per_node = {}
        for node in graph.nodes:
            per_node[node.id] = {
                'status': 'PENDING',
                'output': '',
                'attempts': 0,
                'verified': None,
                'error': '',
            }
        return dict(
            schema_version=STATE_SCHEMA_VERSION,
            policy_version=self.policy().version,
            workflow_slug=graph.slug,
            workflow_revision=graph.revision,
            graph_version=graph.graph_version,
            adapter=graph.adapter,
            session_id=str(session_id or ''),
            input=str(input_text or ''),
            depth=int(depth),
            status='RUNNING',
            nodes=per_node,
            pending_node_id='',
            pending_code='',
            approved_nodes=[],
            output='',
            stop_reason='',
            created_at=0.0,
        )

    def _checkpoint(self, trace, state: dict, initialize: bool = False) -> bool:
        serialized = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        label = f'workflow:{state["workflow_slug"]}@{state["workflow_revision"]}'
        # Nothing reaches disk unencrypted: a failing encryptor means no checkpoint.
        try:
            sealed = self.state_encryptor(serialized)
            sealed_label = self.state_encryptor(label) if initialize else ''
        except Exception:
            return False
        fingerprint = _digest(state)
        if not initialize:
            return self.runtime.checkpoint_orchestrator(trace, sealed, fingerprint, state['status'])
        return self.runtime.initialize_orchestrator(
            trace,
            _digest(state['session_id']),
            sealed_label,
            sealed,
            fingerprint,
            state['status'],
            {'kind': 'workflow'},
            None,
        )

    def load_state(self, task_id: str) -> dict | None:
        snapshot = self.runtime.load_orchestrator_checkpoint(task_id)
        saved = (snapshot or {}).get('checkpoint')
        if not saved:
            return None
        try:
            state = json.loads(self.state_decryptor(saved['state_encrypted']))
        except Exception:
            return None
        return state if state.get('schema_version') == STATE_SCHEMA_VERSION else None

    # Running nodes ---------------------------------------------------------------

    @staticmethod
    def _render_prompt(node: WorkflowNode, state: dict) -> str:
        """Plain string substitution of `{{input}}` and `{{prev}}`, exactly as before.

        The old chain runner only saw the output of the step right before it. In a
        graph that step is the first declared dependency, which matches the straight
        chain the legacy adapter builds.
        """
        upstream = ''
        if node.depends_on:
            first = state['nodes'].get(node.depends_on[0]) or {}
            upstream = str(first.get('output') or '')
        filled = node.task.replace('{{input}}', state.get('input') or '')
        return filled.replace('{{prev}}', upstream)

    async def _execute_node(
        self,
        node: WorkflowNode,
        state: dict,
        executor: NodeExecutor,
        policy: WorkflowPolicy,
        capability_runner: CapabilityRunner | None = None,
    ) -> dict:
        prompt = self._render_prompt(node, state)
        approved = node.id in set(state.get('approved_nodes') or [])
        limit = policy.node_timeout_seconds
        try:
            if node.kind != 'capability':
                raw = await asyncio.wait_for(executor(node, prompt), timeout=limit)
            elif capability_runner is None:
                return _node_error('capability_runner_not_available')
            else:
                raw = await asyncio.wait_for(capability_runner(node, approved), timeout=limit)
        except asyncio.TimeoutError:
            return _node_error('node_timeout')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return _node_error(f'node_error:{type(exc).__name__}')

        if not isinstance(raw, dict):
            raw = {}
        problem = raw.get('error')
        return {
            'status': 'FAILED' if problem else 'COMPLETED',
            'output': str(raw.get('output') or ''),
            'verified': raw.get('verified'),
            'attempts': _as_int(raw.get('attempts'), 1),
            'error': str(problem or ''),
        }

    def _check_nested(self, node: WorkflowNode, depth: int, policy: WorkflowPolicy) -> str:
        """Return an error code when a nested workflow call may not run, else ''."""
        if depth >= policy.max_nesting_depth:
            return 'nesting_depth_exceeded'
        loader = self.graph_loader
        child = loader(node.workflow_slug) if loader else None
        pinned = child is not None and child.revision == node.workflow_revision
        return '' if pinned else 'nested_revision_mismatch'

    async def run(
        self,
        trace,
        graph: WorkflowGraph,
        input_text: str,
        session_id: str,
        executor: NodeExecutor,
        emit: Callable[[dict], Awaitable[None]] | None = None,
        resume_state: dict | None = None,
        depth: int = 0,
        capability_runner: CapabilityRunner | None = None,
    ) -> WorkflowRunResult:
        policy = self.policy()
        task_id = _trace_task(trace)
        log: list[dict] = []

        async def publish(event: dict) -> None:
            log.append(event)
            if emit is not None:
                await emit(event)

        if resume_state:
            state = resume_state
        else:
            state = self._fresh_state(graph, input_text, session_id, depth)
        nodes = state['nodes']

        reused: list[str] = []
        if resume_state is None:
            state['created_at'] = time.time()
            opened = self._checkpoint(trace, state, initialize=True)
            if not opened:
                return _early_failure('checkpoint_unavailable', task_id)
            await publish({'type': 'start', 'workflow': graph.name, 'steps': len(graph.nodes)})
        else:
            # The graph changed revision since the state was saved: the finished nodes
            # no longer line up with the current graph, so refuse to resume.
            if state.get('workflow_revision') != graph.revision:
                return _early_failure('workflow_revision_mismatch', task_id)
            reused = [key for key, item in nodes.items() if item.get('status') == 'COMPLETED']
            await publish({'type': 'resume', 'reused': len(reused), 'workflow': graph.name})

        def done(node_id) -> bool:
            return (nodes.get(node_id) or {}).get('status') == 'COMPLETED'

        finished: list[str] = []

        def outcome_of(status: str, output: str, reason: str, waiting: str = ''):
            return WorkflowRunResult(
                status,
                output,
                reason,
                task_id,
                tuple(finished),
                tuple(reused),
                waiting,
                log,
            )

        for layer in graph.execution_layers():
            todo = []
            for node_id in layer:
                node = graph.node(node_id)
                previous = nodes.get(node_id) or {}
                if previous.get('status') == 'COMPLETED':
                    continue  # never run a finished node again
                if all(done(dep) for dep in node.depends_on):
                    todo.append(node)
                else:
                    nodes[node_id] = {**previous, 'status': 'SKIPPED', 'error': 'dependency_failed'}

            # Stop and ask before any write node or explicit wait point.
            already_ok = set(state.get('approved_nodes') or [])
            gate = next(
                (
                    n
                    for n in todo
                    if n.id not in already_ok and (n.is_write or n.kind == 'wait_user')
                ),
                None,
            )
            if gate is not None:
                reason = 'write_node_needs_confirmation' if gate.is_write else 'wait_user_node'
                state['pending_node_id'] = gate.id
                state['status'] = 'WAITING_USER'
                state['stop_reason'] = reason
                state['pending_code'] = _pending_code(task_id, gate)
                self._checkpoint(trace, state)
                await publish(
                    {
                        'type': 'wait_user',
                        'node': gate.id,
                        'reason': reason,
                        'code': state['pending_code'],
                        'task_id': task_id,
                        'prompt': gate.prompt or gate.task,
                    }
                )
                return outcome_of('WAITING_USER', state.get('output') or '', reason, gate.id)

            if not todo:
                continue

            for node in todo:
                if node.kind == 'workflow_call':
                    problem = self._check_nested(node, depth, policy)
                    if problem:
                        nodes[node.id] = _failed_entry(problem)

            ready = [
                n
                for n in todo
                if n.kind != 'workflow_call' or nodes.get(n.id, {}).get('status') != 'FAILED'
            ]
            width = policy.max_parallel
            for start in range(0, len(ready), width):
                group = ready[start : start + width]
                for node in group:
                    await publish(
                        {
                            'type': 'step_start',
                            'i': node.metadata.get('legacy_index', 0),
                            'node': node.id,
                            'agent': node.agent,
                            'agent_slug': node.agent,
                            'task': self._render_prompt(node, state),
                        }
                    )
                outcomes = await asyncio.gather(
                    *(
                        self._execute_node(node, state, executor, policy, capability_runner)
                        for node in group
                    ),
                    return_exceptions=True,
                )
                for node, outcome in zip(group, outcomes):
                    if isinstance(outcome, BaseException):
                        outcome = _node_error(f'node_error:{type(outcome).__name__}')
                    text = outcome.get('output') or ''
                    nodes[node.id] = {
                        'status': outcome['status'],
                        'output': text,
                        'attempts': _as_int(outcome.get('attempts'), 1),
                        'verified': outcome.get('verified'),
                        'error': outcome.get('error') or '',
                    }
                    if outcome['status'] == 'COMPLETED':
                        finished.append(node.id)
                    await publish(
                        {
                            'type': 'step_done',
                            'i': node.metadata.get('legacy_index', 0),
                            'node': node.id,
                            'agent': node.agent,
                            'agent_slug': node.agent,
                            'output': text,
                            'verified': outcome.get('verified'),
                        }
                    )
                # Save before the next batch so a crash here keeps what already ran.
                # A failed save usually means another process resumed this same task
                # (optimistic lock lost); carrying on would run nodes twice.
                if not self._checkpoint(trace, state):
                    await publish({'type': 'error', 'content': 'checkpoint_failed'})
                    return outcome_of('FAILED', state.get('output') or '', 'checkpoint_failed')

        broken = any(item.get('status') == 'FAILED' for item in nodes.values())
        final = nodes.get(graph.output_node_id) or {}
        state['output'] = str(final.get('output') or '')
        state['status'] = 'FAILED' if broken else 'COMPLETED'
        state['stop_reason'] = 'node_failed' if broken else 'objective_satisfied'
        state['pending_node_id'] = ''
        self._checkpoint(trace, state)
        await publish({'type': 'done', 'result': state['output']})
        return outcome_of(state['status'], state['output'], state['stop_reason'])

    async def resume(
        self,
        trace,
        task_id: str,
        graph: WorkflowGraph,
        executor: NodeExecutor,
        emit: Callable[[dict], Awaitable[None]] | None = None,
        confirmed_node_id: str = '',
        confirmation_code: str = '',
        capability_runner: CapabilityRunner | None = None,
    ) -> WorkflowRunResult:
        """Continue from the saved state; finished nodes keep their output untouched."""
        state = self.load_state(task_id)
        if state is None:
            return _early_failure('workflow_state_unavailable', task_id)

        waiting_on = state.get('pending_node_id') or ''
        if waiting_on:
            held = state.get('output') or ''
            wanted = str(state.get('pending_code') or '')
            given = str(confirmation_code or '').strip().upper()
            # The approval must match this exact intent; a wrong code changes nothing.
            if wanted and given != wanted:
                return WorkflowRunResult(
                    'WAITING_USER',
                    held,
                    'confirmation_code_mismatch',
                    task_id,
                    pending_node_id=waiting_on,
                )
            if confirmed_node_id != waiting_on:
                return WorkflowRunResult(
                    'WAITING_USER',
                    held,
                    state.get('stop_reason') or 'wait_user_node',
                    task_id,
                    pending_node_id=waiting_on,
                )

            gate = graph.node(waiting_on)
            if gate is not None and gate.kind == 'wait_user':
                state['nodes'][waiting_on] = {
                    'status': 'COMPLETED',
                    'output': state.get('input') or '',
                    'attempts': 1,
                    'verified': True,
                    'error': '',
                }
            state['pending_node_id'] = ''
            state['pending_code'] = ''
            state['status'] = 'RUNNING'
            # Record the approval in the saved state so the next pass does not stop
            # here again; the list is the proof of consent and travels with it.
            granted = list(state.get('approved_nodes') or [])
            if waiting_on not in granted:
                granted.append(waiting_on)
            state['approved_nodes'] = granted

        return await self.run(
            trace,
            graph,
            state.get('input') or '',
            state.get('session_id') or '',
            executor,
            emit,
            resume_state=state,
            depth=_as_int(state.get('depth'), 0),
            capability_runner=capability_runner,
        )
