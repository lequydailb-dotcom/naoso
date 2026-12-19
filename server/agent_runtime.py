"""Adaptive Runtime phase 11: an agent is a workflow that may plan again.

Phase 10 runs a workflow over a fixed graph. Phase 11 adds one thing: when the run is over and the
Quality Gate is not yet happy, the agent may propose extra nodes and keep going, inside the budget
and the permissions it held from the start.

The rule this module exists to protect, and the easiest one to break:

    **A new plan NEVER gains a permission.**

The capability set is pinned when the run begins. A node the model proposes may only reuse what
that set already holds, so a model cannot widen its own reach by writing a new plan. That is why
the check lives here in code and not in a prompt.

A run ends in one of three ways and no fourth: the goal is met, the budget is spent, or the same
failure trace comes back. The last one goes to the user instead of being retried forever.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any, Optional

import localefmt
import workflow_graph
import workflow_runtime

AGENT_POLICY_VERSION = 'agent-replan-canary-v1'

# The extra planner gets (objective, state summary, granted permissions) and answers with a list of
# proposed nodes. An empty list means it has nothing more to try.
Planner = Callable[[str, dict, dict], Awaitable[list[dict]]]

# Stop reasons where the runtime itself called a halt, which is not the same as "not good enough
# yet". Planning again over these would be wrong, so the agent stops with them.
_RUNTIME_TERMINAL_REASONS = frozenset(
    (
        'checkpoint_failed',
        'workflow_revision_mismatch',
        'checkpoint_unavailable',
        'workflow_state_unavailable',
    )
)

# Node kinds a new plan may add. workflow_call, compensation and wait_user are declared by the
# workflow's author, never slipped in by the model halfway through.
_PLANNABLE_KINDS = ('model_step', 'capability')

# What a freshly added node looks like in the saved state before it runs.
_PENDING_NODE = dict(status='PENDING', output='', attempts=0, verified=None, error='')

_SAME_FAILURE_NOTE = (
    'Agent gặp lại đúng một lỗi nhiều lần nên dừng để bạn xem.',
    'The agent hit the same error several times, so it stopped for you to look.',
)
_UNGRANTED_NOTE = (
    'Kế hoạch mới đòi quyền chưa được cấp nên Naota đã dừng.',
    'The new plan needs permissions that were not granted, so Naota stopped.',
)


def _whole(value: Any, fallback: int) -> int:
    with contextlib.suppress(TypeError, ValueError, OverflowError):
        return int(value)
    return int(fallback)


def _within(raw: dict, key: str, fallback: int, low: int, high: int) -> int:
    """The setting `key` as a whole number held inside [low, high]."""
    return max(low, min(_whole(raw.get(key), fallback), high))


def _digest(value: Any) -> str:
    canonical = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str
    )
    return hashlib.sha256(canonical.encode('utf-8', errors='replace')).hexdigest()


def _clean(item: dict, key: str) -> str:
    return str(item.get(key) or '').strip()


class PermissionEscalation(PermissionError):
    """A new plan asked for a permission it was never given. The run stops; nothing is widened."""


@dataclasses.dataclass(frozen=True)
class AgentPolicy:
    """Who may run as an agent and how far a run may plan, read from `context_runtime.agent_canary`."""

    mode: str  # 'canary' or 'on' lets agents run; anything else keeps them off
    allocation_basis_points: int  # share of sessions let in, in hundredths of a percent
    salt: str  # mixed into the session bucket so a new salt reshuffles who gets in
    allowed_slugs: tuple[str, ...]  # the only workflows that may run as agents
    max_replan_rounds: int  # planning rounds after the first run
    max_total_nodes: int  # ceiling for the whole graph, added nodes included
    max_nodes_per_replan: int  # nodes one planning round may add
    failure_repeat_limit: int  # sightings of one failure trace before the user is asked
    version: str  # policy label kept in traces

    @classmethod
    def from_settings(cls, settings: dict) -> 'AgentPolicy':
        runtime = (settings or {}).get('context_runtime') or {}
        if not isinstance(runtime, dict):
            runtime = {}
        canary = runtime.get('agent_canary')
        if not isinstance(canary, dict):
            canary = {}
        slugs = (str(entry).strip() for entry in (canary.get('allowed_slugs') or []))
        return cls(
            mode=str(canary.get('mode', runtime.get('mode', 'off'))).casefold(),
            allocation_basis_points=_within(canary, 'allocation_basis_points', 0, 0, 10_000),
            salt=str(canary.get('salt') or AGENT_POLICY_VERSION),
            allowed_slugs=tuple(slug for slug in slugs if slug),
            max_replan_rounds=_within(canary, 'max_replan_rounds', 2, 0, 8),
            max_total_nodes=_within(canary, 'max_total_nodes', 24, 1, workflow_graph.MAX_NODES),
            max_nodes_per_replan=_within(canary, 'max_nodes_per_replan', 3, 1, 8),
            failure_repeat_limit=_within(canary, 'failure_repeat_limit', 2, 1, 5),
            version=str(canary.get('policy_version') or AGENT_POLICY_VERSION)[:120],
        )

    def admits(self, slug: str, session_id: str) -> tuple[bool, int, str]:
        """(admitted, the session's bucket, reason), checked in a fixed order."""
        import fast_path_runtime

        bucket = fast_path_runtime.stable_bucket(session_id, self.salt)
        if self.mode not in ('canary', 'on'):
            verdict = 'mode_not_canary'
        elif bucket >= self.allocation_basis_points:
            verdict = 'outside_allocation'
        elif slug not in self.allowed_slugs:
            verdict = 'agent_not_allowlisted'
        else:
            verdict = 'admitted'
        return verdict == 'admitted', bucket, verdict


@dataclasses.dataclass(frozen=True)
class CapabilityGrant:
    """The permissions pinned at the start. Read only: no path exists that widens them."""

    agent_slugs: frozenset[str]  # agents the original graph already uses
    capability_names: frozenset[str]  # connection tools it calls, by name
    capability_ids: frozenset[str]  # the same tools, by registry id
    allows_write: bool  # True only when the original graph already writes
    allows_nested_workflow: bool  # the graph calls another workflow

    @classmethod
    def from_graph(cls, graph: workflow_graph.WorkflowGraph) -> 'CapabilityGrant':
        nodes = graph.nodes
        return cls(
            agent_slugs=frozenset(node.agent for node in nodes if node.agent),
            capability_names=frozenset(
                node.capability_name for node in nodes if node.capability_name
            ),
            capability_ids=frozenset(node.capability_id for node in nodes if node.capability_id),
            allows_write=bool(graph.write_node_ids),
            allows_nested_workflow=any(node.kind == 'workflow_call' for node in nodes),
        )

    def offer(self) -> dict:
        """What the planner is told it may use."""
        return dict(
            agents=sorted(self.agent_slugs),
            capabilities=sorted(self.capability_names),
            allows_write=self.allows_write,
        )

    def check(self, node: workflow_graph.WorkflowNode) -> str:
        """The reason code when `node` reaches past the grant, '' when it stays inside."""
        if node.kind not in _PLANNABLE_KINDS:
            return f'replan_node_kind_not_allowed:{node.kind}'
        if node.kind == 'model_step':
            return self._agent_problem(node)
        return self._capability_problem(node)

    def _agent_problem(self, step: workflow_graph.WorkflowNode) -> str:
        worker, checker = step.agent, step.verify_agent
        if worker not in self.agent_slugs:
            return f'replan_agent_not_granted:{worker[:40]}'
        if checker and checker not in self.agent_slugs:
            return f'replan_verify_agent_not_granted:{checker[:40]}'
        return ''

    def _capability_problem(self, step: workflow_graph.WorkflowNode) -> str:
        if step.effect == 'write' and not self.allows_write:
            return 'replan_write_not_granted'
        wanted_id, wanted_name = step.capability_id, step.capability_name
        if wanted_id and wanted_id not in self.capability_ids:
            return f'replan_capability_id_not_granted:{wanted_id[:40]}'
        if wanted_name and wanted_name not in self.capability_names:
            return f'replan_capability_not_granted:{wanted_name[:40]}'
        return ''


@dataclasses.dataclass
class AgentRunResult:
    status: str  # COMPLETED, WAITING_USER, STOPPED, ESCALATED or FAILED
    output: str = ''
    stop_reason: str = ''
    task_id: str = ''
    replan_rounds: int = 0  # planning rounds that were started
    added_node_ids: tuple[str, ...] = ()  # ids of the nodes planning added, in order
    escalation: str = ''  # what the user is told when the run stopped for them
    events: list[dict] = dataclasses.field(default_factory=list)
    # The node the output came from. When the final output node failed, the result of the latest
    # finished node is returned instead, and the user has to know what they are reading.
    output_node_id: str = ''


def _usable_output(state: dict, wanted_node: str) -> tuple[str, str]:
    """(output, node id): the wanted node's output, else the LATEST finished node with one.

    A failed planning round must not wipe out what earlier rounds produced: an empty answer while a
    good result exists is far worse than the older result with its source named."""
    nodes = state.get('nodes') or {}
    text = (nodes.get(wanted_node) or {}).get('output') or ''
    if text:
        return text, wanted_node
    for node_id, record in reversed(list(nodes.items())):
        record = record or {}
        if record.get('status') == 'COMPLETED' and record.get('output'):
            return record['output'], node_id
    return '', ''


def _failure_trace(state: dict) -> str:
    """Fingerprint of one round's failures: which node failed and why, without its content."""
    failed = [
        (node_id, str((record or {}).get('error') or ''))
        for node_id, record in (state.get('nodes') or {}).items()
        if (record or {}).get('status') == 'FAILED'
    ]
    return _digest(sorted(failed)) if failed else ''


def _proposed_node(
    item: dict, new_id: str, parents: list[str], round_no: int
) -> workflow_graph.WorkflowNode:
    capability = item.get('capability') or item.get('capability_name') or ''
    return workflow_graph.WorkflowNode(
        id=new_id,
        kind=str(item.get('kind') or 'model_step'),
        depends_on=tuple(parents),
        agent=_clean(item, 'agent'),
        task=str(item.get('task') or ''),
        verify_agent=_clean(item, 'verify_agent'),
        max_retries=max(0, _whole(item.get('max_retries', 1), 0)),
        capability_id=_clean(item, 'capability_id'),
        capability_name=str(capability).strip(),
        effect=str(item.get('effect') or 'none').strip(),
        metadata={'replan_round': round_no},
    )


def _added_view(node: workflow_graph.WorkflowNode) -> dict:
    return dict(
        id=node.id,
        kind=node.kind,
        agent=node.agent,
        task=node.task,
        capability_name=node.capability_name,
        capability_id=node.capability_id,
        effect=node.effect,
        depends_on=list(node.depends_on),
    )


@dataclasses.dataclass
class _Progress:
    """Where one agent run stands between its rounds."""

    graph: workflow_graph.WorkflowGraph
    state: Optional[dict] = None
    outcome: Optional[workflow_runtime.WorkflowRunResult] = None
    decision: str = ''
    rounds: int = 0
    added: list = dataclasses.field(default_factory=list)
    events: list = dataclasses.field(default_factory=list)
    failure_counts: dict = dataclasses.field(default_factory=dict)

    def result(
        self, status: str, reason: str, note: str = '', keep_output: bool = False
    ) -> AgentRunResult:
        if keep_output:
            text, source_node = self.outcome.output, ''
        else:
            text, source_node = _usable_output(self.state or {}, self.graph.output_node_id)
        return AgentRunResult(
            status=status,
            output=text,
            stop_reason=reason,
            task_id=self.outcome.task_id,
            replan_rounds=self.rounds,
            added_node_ids=tuple(self.added),
            escalation=note,
            events=self.events,
            output_node_id=source_node,
        )

    def repeats_failure(self, limit: int) -> bool:
        """Counts this round's failure trace; True once the same trace was seen `limit` times."""
        trace_key = _failure_trace(self.state)
        if not trace_key:
            return False
        seen = self.failure_counts.get(trace_key, 0) + 1
        self.failure_counts[trace_key] = seen
        return seen >= limit

    def summary(self, objective: str) -> dict:
        """The state as the planner sees it: each node's status and error, never its output."""
        node_states = {
            node_id: {'status': entry.get('status'), 'error': entry.get('error')}
            for node_id, entry in (self.state.get('nodes') or {}).items()
        }
        return {'objective': objective, 'nodes': node_states, 'decision': self.decision}

    def grow(self, extend, new_nodes: list) -> list:
        """Adds the accepted nodes to the graph and to the saved state; returns their ids."""
        new_ids = [node.id for node in new_nodes]
        self.added.extend(new_ids)
        self.graph = extend(self.graph, new_nodes, new_ids[-1])
        # The revision moves on OPENLY: this is a controlled replan, quite unlike a workflow
        # definition edited behind the run's back (which stays blocked).
        self.state['workflow_revision'] = self.graph.revision
        for node_id in new_ids:
            self.state['nodes'][node_id] = dict(_PENDING_NODE)
        self.state['status'] = 'RUNNING'
        return new_ids


class AgentRunner:
    """Runs a workflow, then lets it plan more steps inside exactly the permissions it was given."""

    def __init__(
        self,
        canary: workflow_runtime.WorkflowCanary,
        settings_reader: Callable[[], dict],
        quality_gate=None,
    ):
        self.canary = canary
        self.settings_reader = settings_reader
        self.quality_gate = quality_gate

    def policy(self) -> AgentPolicy:
        # unreadable or broken settings fall back to the defaults, which keep agents off
        with contextlib.suppress(Exception):
            return AgentPolicy.from_settings(self.settings_reader() or {})
        return AgentPolicy.from_settings({})

    def _validated_nodes(
        self,
        candidates: list[dict],
        grant: CapabilityGrant,
        existing_ids: set[str],
        round_index: int,
        limits: AgentPolicy,
    ) -> list[workflow_graph.WorkflowNode]:
        """Turns the model's proposal into nodes and refuses anything past the grant."""
        if len(candidates) > limits.max_nodes_per_replan:
            raise PermissionEscalation('replan_too_many_nodes')
        accepted: list[workflow_graph.WorkflowNode] = []
        for position, candidate in enumerate(candidates or []):
            if not isinstance(candidate, dict):
                raise PermissionEscalation('replan_node_not_mapping')
            parents = [str(dep) for dep in (candidate.get('depends_on') or []) if str(dep)]
            # Only nodes that ALREADY exist may be depended on, which makes a cycle impossible.
            unknown = next((dep for dep in parents if dep not in existing_ids), None)
            if unknown is not None:
                raise PermissionEscalation(f'replan_unknown_dependency:{unknown[:40]}')
            node = _proposed_node(candidate, f'r{round_index}_{position}', parents, round_index)
            problem = grant.check(node)
            if problem:
                # The safety line: a node asking for an ungranted permission halts the whole
                # round. It is never dropped quietly while the rest runs.
                raise PermissionEscalation(problem)
            accepted.append(node)
            existing_ids.add(node.id)
        return accepted

    @staticmethod
    def _extend(
        graph: workflow_graph.WorkflowGraph,
        new_nodes: list[workflow_graph.WorkflowNode],
        output_node_id: str,
    ) -> workflow_graph.WorkflowGraph:
        """The graph plus `new_nodes`, under a revision derived from what was added. Like a freshly
        built graph, it carries the default allows_replan and graph_version."""
        added = {'base': graph.revision, 'added': [_added_view(node) for node in new_nodes]}
        return dataclasses.replace(
            graph,
            nodes=tuple(graph.nodes) + tuple(new_nodes),
            output_node_id=output_node_id,
            revision=_digest(added),
            allows_replan=False,
            graph_version=workflow_graph.WORKFLOW_GRAPH_VERSION,
        )

    async def run(
        self,
        trace,
        graph: workflow_graph.WorkflowGraph,
        input_text: str,
        session_id: str,
        executor,
        planner: Planner,
        emit: Optional[Callable[[dict], Awaitable[None]]] = None,
        capability_runner=None,
    ) -> AgentRunResult:
        limits = self.policy()
        pinned = CapabilityGrant.from_graph(graph)
        progress = _Progress(graph)

        async def collect(event: dict) -> None:
            progress.events.append(event)
            if emit is None:
                return
            await emit(event)

        while True:
            progress.outcome = await self.canary.run(
                trace,
                progress.graph,
                input_text,
                session_id,
                executor,
                collect,
                resume_state=progress.state,
                capability_runner=capability_runner,
            )
            ended = self._settle(progress, limits)
            if ended is not None:
                return ended
            # The same failure again means more tries will not help: hand it to the user.
            if progress.repeats_failure(limits.failure_repeat_limit):
                await collect({'type': 'escalation', 'reason': 'repeated_failure_signature'})
                note = localefmt.chu(*_SAME_FAILURE_NOTE)
                return progress.result('ESCALATED', 'repeated_failure_signature', note)
            if progress.rounds >= limits.max_replan_rounds:
                return progress.result('STOPPED', 'replan_budget_exhausted')
            node_count = len(progress.graph.nodes)
            if node_count >= limits.max_total_nodes:
                return progress.result('STOPPED', 'node_budget_exhausted')

            try:
                ideas = await planner(input_text, progress.summary(input_text), pinned.offer())
            except Exception as failure:
                return progress.result('STOPPED', f'planner_error:{type(failure).__name__}')
            if not ideas:
                return progress.result('STOPPED', 'planner_had_nothing_to_add')

            progress.rounds += 1
            known_ids = {node.id for node in progress.graph.nodes}
            try:
                new_nodes = self._validated_nodes(
                    list(ideas), pinned, known_ids, progress.rounds, limits
                )
            except PermissionEscalation as refused:
                await collect({'type': 'escalation', 'reason': str(refused)})
                note = localefmt.chu(*_UNGRANTED_NOTE)
                return progress.result('ESCALATED', str(refused), note)
            if node_count + len(new_nodes) > limits.max_total_nodes:
                return progress.result('STOPPED', 'node_budget_exhausted')

            new_ids = progress.grow(self._extend, new_nodes)
            await collect({'type': 'replan', 'round': progress.rounds, 'added': new_ids})

    def _settle(self, progress: '_Progress', limits: AgentPolicy) -> Optional[AgentRunResult]:
        """Loads the saved state after a run and returns the result when this round ends the run
        on its own: waiting for the user, a runtime halt, lost state, or the goal met."""
        outcome = progress.outcome
        task = outcome.task_id
        # `collect` already holds every event. Merging outcome.events as well would be wrong:
        # removing duplicates by VALUE swallows events that legitimately repeat.
        progress.state = self.canary.load_state(task) if task else None
        if outcome.status == 'WAITING_USER':
            return progress.result(outcome.status, outcome.stop_reason, keep_output=True)
        if outcome.stop_reason in _RUNTIME_TERMINAL_REASONS:
            # Not "short of the goal" but the runtime saying stop: a failed checkpoint means another
            # process holds the task, a revision mismatch means the definition changed. Planning
            # again now would run over someone else.
            return progress.result('STOPPED', outcome.stop_reason)
        if progress.state is None:
            return progress.result('FAILED', 'agent_state_unavailable', keep_output=True)
        progress.decision = self._evaluate(outcome, progress.state)
        if progress.decision == 'pass':
            return progress.result('COMPLETED', 'objective_satisfied')
        return None

    def _evaluate(self, outcome: workflow_runtime.WorkflowRunResult, state: dict) -> str:
        """The Quality Gate says whether the result is enough. Without a gate, node status decides."""
        if outcome.status != 'COMPLETED':
            return 'gather_more'
        gate = self.quality_gate
        if gate is None:
            return 'pass'
        try:
            verdict = gate.evaluate(state.get('input') or '', outcome.output or '', 'workflow')
        except Exception:  # a gate that breaks never holds a finished run back
            return 'pass'
        return 'pass' if verdict.status == 'pass' else verdict.status
