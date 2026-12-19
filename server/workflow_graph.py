"""Adaptive Runtime phase 10: a workflow seen as a capability graph.

Pure data only. Nothing here does I/O, calls a model or opens SQLite: a workflow definition goes in
and a checked graph comes out, together with its input/output contracts and a content-addressed
revision. That keeps validation testable without standing up the whole system.

The graph can come from two formats:

- `compile_legacy_workflow` adapts the format IN USE today (`steps[]`, each with exactly agent,
  task, verify_agent and max_retries). Those workflows declare no data contract at all, so the
  adapter has to INFER one rather than read it, and it infers whatever keeps behaviour unchanged:
  one string goes in, the string of the last step comes out.
- `compile_native_workflow` reads the newer `nodes[]` format, which allows depends_on, conditions,
  parallel branches, waiting on the user and calling a child workflow pinned by revision.
"""

from __future__ import annotations

import hashlib
import json
import re
import contextlib
import dataclasses

WORKFLOW_GRAPH_VERSION = 'workflow-graph-v1'
LEGACY_ADAPTER_VERSION = 'legacy-linear-v1'
NATIVE_ADAPTER_VERSION = 'native-dag-v1'

# Policy ceilings, not a selection rule. Going past one refuses to compile; nothing is trimmed
# quietly.
MAX_NODES = 64
MAX_NESTING_DEPTH = 3
MAX_PARALLEL_WIDTH = 8

NODE_KINDS = frozenset(
    ('model_step', 'capability', 'condition', 'wait_user', 'workflow_call', 'compensation')
)
# As in phase 9, no configuration of phase 10 opens the `dangerous` effect.
ALLOWED_EFFECTS = frozenset(('none', 'read', 'write'))

# Shapes shared by the annotations below.
Names = tuple[str, ...]
JsonObject = dict
Layers = tuple[Names, ...]

_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,79}$')
_NODE_ID_RE = re.compile(r'^[a-zA-Z0-9_-]{1,64}$')
_TOOL_NAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]{0,63}$')
_MAX_STEP_TOOLS = 16
_TRUE_STATUS_WORDS = ('active', 'on', 'true', 'yes', '1')


def workflow_status(meta: object) -> str:
    """'active' or 'off' for the frontmatter of a workflow, whatever YAML turned it into.

    YAML 1.1 reads a hand-written `status: off` (older naota-builder templates left it unquoted)
    as the boolean False, and `status: on` as True; the toggle compared against "active" and the
    UI showed False. No status at all counts as "off", the same as the Studio list.
    """
    status = meta.get('status') if isinstance(meta, dict) else None
    if status is True:
        return 'active'
    if status is None or status is False:
        return 'off'
    return 'active' if str(status).strip().lower() in _TRUE_STATUS_WORDS else 'off'


def step_tools(step: object) -> Names:
    """The extra tools a single workflow step declares, such as `tools: [naota_generate_image]`.

    Names only: what each name may grant is up to the runner (main._workflow_agent_helpers),
    never this module. A list or a comma-separated string is accepted; anything that is not a
    plain tool name is dropped.
    """
    declared = step.get('tools') if isinstance(step, dict) else None
    if isinstance(declared, str):
        declared = declared.split(',')
    if not isinstance(declared, (list, tuple)):
        return ()
    names = []
    for entry in declared:
        candidate = str(entry or '').strip()
        if candidate not in names and _TOOL_NAME_RE.match(candidate):
            names.append(candidate)
    return tuple(names[:_MAX_STEP_TOOLS])


class WorkflowContractError(ValueError):
    """The workflow definition is invalid. Always fails closed; nothing is repaired."""


def _sha(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(text.encode('utf-8', errors='replace')).hexdigest()


def _int(value: object, default: int) -> int:
    """`int(value)`, or `default` when the value does not convert."""
    with contextlib.suppress(TypeError, ValueError, OverflowError):
        return int(value)
    return int(default)


def _retries(value: object) -> int:
    # Same conversion as the old runner: missing, zero or unparsable all become 0.
    return max(0, _int(value, 0))


@dataclasses.dataclass(frozen=True)
class WorkflowNode:
    id: str  # unique within its graph
    kind: str  # one of NODE_KINDS
    depends_on: Names = ()
    # Fields read by a model_step node.
    agent: str = ''
    task: str = ''
    verify_agent: str = ''
    max_retries: int = 1  # extra attempts after a failed verification
    # Fields read by a capability node.
    capability_id: str = ''
    capability_name: str = ''
    effect: str = 'none'
    arguments: JsonObject = dataclasses.field(default_factory=dict)
    # Fields read by a workflow_call node.
    workflow_slug: str = ''
    workflow_revision: str = ''
    # Read by a condition node.
    when: JsonObject = dataclasses.field(default_factory=dict)
    # Read by a compensation node.
    compensates: str = ''
    # Read by a wait_user node.
    prompt: str = ''
    metadata: JsonObject = dataclasses.field(default_factory=dict)

    @property
    def is_write(self) -> bool:
        return self.effect == 'write' and self.kind == 'capability'


def _topological_layers(nodes) -> list[Names]:
    """Group node ids into layers that can run in parallel while honouring depends_on."""
    waiting = {node.id: set(node.depends_on) for node in nodes}
    finished: set[str] = set()
    layers: list[Names] = []
    while waiting:
        layer = tuple(sorted(key for key, needs in waiting.items() if needs <= finished))
        if not layer:
            raise WorkflowContractError('workflow_graph_cycle')
        layers.append(layer)
        for key in layer:
            del waiting[key]
        finished.update(layer)
    return layers


@dataclasses.dataclass(frozen=True)
class WorkflowGraph:
    """A compiled workflow.

    `allows_replan` is where phase 10 meets phase 11: an ordinary workflow has a fixed graph,
    and the agent may propose extra nodes after a run, though only within the granted rights.
    """

    slug: str  # the workflow file's name
    name: str  # display name
    description: str  # one line for lists
    status: str  # as written in the frontmatter
    nodes: tuple[WorkflowNode, ...]
    input_contract: JsonObject
    output_contract: JsonObject
    output_node_id: str  # the node whose output is the workflow's result
    revision: str  # content address of what was compiled
    source_hash: str  # hash of the raw frontmatter
    adapter: str  # which compiler built the graph
    resumable: bool  # whether a broken run may pick up again
    max_risk: str  # none, read or write
    compensation: JsonObject  # compensated node id -> compensating node id
    allows_replan: bool = False  # phase 11 may add nodes after a run
    graph_version: str = WORKFLOW_GRAPH_VERSION  # format of this object

    def node(self, node_id: str) -> 'WorkflowNode | None':
        return next((candidate for candidate in self.nodes if candidate.id == node_id), None)

    @property
    def write_node_ids(self) -> Names:
        return tuple(candidate.id for candidate in self.nodes if candidate.is_write)

    @property
    def nested_slugs(self) -> Names:
        called = [
            candidate.workflow_slug
            for candidate in self.nodes
            if candidate.kind == 'workflow_call' and candidate.workflow_slug
        ]
        return tuple(dict.fromkeys(called))

    def execution_layers(self) -> Layers:
        """Layers of node ids that can run side by side; validation already ruled out cycles."""
        return tuple(_topological_layers(self.nodes))


def _fail(code: str):
    raise WorkflowContractError(code)


def _check_kind_rules(candidate: WorkflowNode, earlier: set[str]) -> None:
    kind = candidate.kind
    if kind == 'model_step' and not candidate.agent:
        _fail(f'model_step_without_agent:{candidate.id}')
    if kind == 'capability':
        if candidate.effect not in ALLOWED_EFFECTS:
            _fail(f'effect_not_allowed:{candidate.effect[:40]}')
        if not (candidate.capability_id or candidate.capability_name):
            _fail(f'capability_node_without_target:{candidate.id}')
    if kind == 'workflow_call':
        if not _SLUG_RE.match(candidate.workflow_slug or ''):
            _fail(f'invalid_nested_slug:{candidate.id}')
        # The revision MUST be pinned: if the child changes mid-way without the parent
        # knowing, lineage means nothing and a resume cannot be reproduced.
        if not candidate.workflow_revision:
            _fail(f'nested_workflow_without_revision:{candidate.id}')
    if kind == 'compensation' and candidate.compensates not in earlier:
        _fail(f'compensation_for_unknown_node:{candidate.id}')


def _validate_nodes(nodes: list) -> list:
    """Raise WorkflowContractError for the first rule `nodes` breaks; else hand them back."""
    if not nodes:
        _fail('workflow_has_no_nodes')
    if len(nodes) > MAX_NODES:
        _fail('workflow_too_many_nodes')
    earlier: set[str] = set()
    for current in nodes:
        short_id = current.id[:40]
        if not _NODE_ID_RE.match(current.id):
            _fail(f'invalid_node_id:{short_id}')
        if current.id in earlier:
            _fail(f'duplicate_node_id:{short_id}')
        if current.kind not in NODE_KINDS:
            _fail(f'unknown_node_kind:{current.kind[:40]}')
        # A dependency may only name a node declared BEFORE this one. That makes a cycle
        # impossible by construction while still expressing every DAG, since each DAG has at
        # least one topological order.
        unknown = [dep for dep in current.depends_on if dep not in earlier]
        if unknown:
            _fail(f'unknown_or_forward_dependency:{unknown[0][:40]}')
        _check_kind_rules(current, earlier)
        earlier.add(current.id)
    if max(map(len, _topological_layers(nodes))) > MAX_PARALLEL_WIDTH:
        _fail('workflow_parallel_width_exceeded')
    return nodes


def _risk_of(nodes: list) -> str:
    if any(node.is_write for node in nodes):
        return 'write'
    reads = any(node.effect == 'read' and node.kind == 'capability' for node in nodes)
    return 'read' if reads else 'none'


def _derived_contract(field_name: str, required: list, **extra) -> dict:
    contract = {
        'type': 'object',
        'properties': {field_name: {'type': 'string'}},
        'required': required,
        'additionalProperties': False,
        'derived': True,
    }
    contract.update(extra)
    return contract


def _clean(value: object) -> str:
    return str(value or '').strip()


def _replan_allowed(meta: dict) -> bool:
    return bool(meta.get('agent') or meta.get('allows_replan'))


def _revision(slug: str, adapter: str, **content) -> str:
    """Content address of a compiled graph: what the adapter hashed, tagged with its versions."""
    return _sha(dict(content, slug=slug, adapter=adapter, graph_version=WORKFLOW_GRAPH_VERSION))


def _build(meta: JsonObject, slug: str, nodes: list, adapter: str, **specific) -> WorkflowGraph:
    """The graph fields both adapters fill the same way, plus what `specific` adds."""
    return WorkflowGraph(
        slug=slug,
        name=str(meta.get('name') or slug),
        description=str(meta.get('description') or ''),
        status=str(meta.get('status') or 'active'),
        nodes=tuple(nodes),
        source_hash=_sha(meta),
        adapter=adapter,
        max_risk=_risk_of(nodes),
        allows_replan=_replan_allowed(meta),
        **specific,
    )


def _legacy_node(index: int, step: object) -> WorkflowNode:
    if not isinstance(step, dict):
        _fail(f'legacy_step_not_mapping:{index}')
    agent = _clean(step.get('agent'))
    if not agent:
        _fail(f'legacy_step_without_agent:{index}')
    tools = step_tools(step)
    extra = {'legacy_index': index}
    if tools:
        extra['tools'] = list(tools)
    return WorkflowNode(
        id='s%d' % index,
        kind='model_step',
        depends_on=('s%d' % (index - 1),) if index > 0 else (),
        agent=agent,
        task=str(step.get('task') or ''),
        verify_agent=_clean(step.get('verify_agent')),
        max_retries=_retries(step.get('max_retries', 1)),
        metadata=extra,
    )


def compile_legacy_workflow(meta: JsonObject, slug: str) -> WorkflowGraph:
    """Wrap the workflow format in use today in a graph, with behaviour UNCHANGED.

    Old workflows run step after step, pass data by substituting `{{prev}}` into strings, and
    only the last step's output is observable. The adapter keeps all three: the nodes form one
    straight chain, the data edges stay strings, and `output_node_id` is the last node.
    """
    if not isinstance(meta, dict):
        meta = {}
    steps = meta.get('steps')
    if not isinstance(steps, list):
        steps = []
    nodes = _validate_nodes([_legacy_node(index, step) for index, step in enumerate(steps)])
    hashed_steps = [
        {
            'id': node.id,
            'agent': node.agent,
            'task': node.task,
            'verify_agent': node.verify_agent,
            'max_retries': node.max_retries,
        }
        for node in nodes
    ]
    revision = _revision(slug, LEGACY_ADAPTER_VERSION, steps=hashed_steps)
    return _build(
        meta,
        slug,
        nodes,
        LEGACY_ADAPTER_VERSION,
        # These contracts are INFERRED: an old workflow declares none in its file.
        input_contract=_derived_contract('input', []),
        output_contract=_derived_contract(
            'output', ['output'], note='Chỉ output của node cuối, đúng như runner cũ.'
        ),
        output_node_id=nodes[-1].id,
        revision=revision,
        # Every old node is a model step, so running one of them again is safe.
        resumable=True,
        compensation={},
    )


def _native_node(index: int, item: object) -> WorkflowNode:
    if not isinstance(item, dict):
        _fail(f'node_not_mapping:{index}')
    needs = item.get('depends_on') or []
    if not isinstance(needs, list):
        needs = [needs]
    arguments, when = item.get('arguments'), item.get('when')
    return WorkflowNode(
        id=str(item.get('id') or 'n%d' % index),
        kind=str(item.get('kind') or 'model_step'),
        depends_on=tuple(str(need) for need in needs if str(need)),
        agent=_clean(item.get('agent')),
        task=str(item.get('task') or ''),
        verify_agent=_clean(item.get('verify_agent')),
        max_retries=_retries(item.get('max_retries', 1)),
        capability_id=_clean(item.get('capability_id')),
        capability_name=_clean(item.get('capability') or item.get('capability_name')),
        effect=str(item.get('effect') or 'none').strip(),
        arguments=arguments if isinstance(arguments, dict) else {},
        workflow_slug=_clean(item.get('workflow') or item.get('workflow_slug')),
        workflow_revision=_clean(item.get('workflow_revision')),
        when=when if isinstance(when, dict) else {},
        compensates=_clean(item.get('compensates')),
        prompt=str(item.get('prompt') or ''),
        metadata={'declared_index': index},
    )


# The node fields that feed the native revision hash.
_HASHED_NATIVE_FIELDS = (
    'id',
    'kind',
    'agent',
    'task',
    'verify_agent',
    'max_retries',
    'capability_id',
    'capability_name',
    'effect',
    'arguments',
    'workflow_slug',
    'workflow_revision',
    'when',
    'compensates',
    'prompt',
)


def _hashed_native_node(node: WorkflowNode) -> dict:
    entry = {name: getattr(node, name) for name in _HASHED_NATIVE_FIELDS}
    entry['depends_on'] = list(node.depends_on)
    return entry


def compile_native_workflow(meta: JsonObject, slug: str) -> WorkflowGraph:
    """The newer format: `nodes[]` spelling out depends_on, effects and child workflows."""
    if not isinstance(meta, dict):
        meta = {}
    declared_nodes = meta.get('nodes')
    if not isinstance(declared_nodes, list):
        declared_nodes = []
    nodes = _validate_nodes(
        [_native_node(index, item) for index, item in enumerate(declared_nodes)]
    )
    output_node = str(meta.get('output_node') or (nodes[-1].id if nodes else ''))
    if output_node not in {node.id for node in nodes}:
        _fail(f'unknown_output_node:{output_node[:40]}')
    given_input, given_output = meta.get('input_contract'), meta.get('output_contract')
    revision = _revision(
        slug,
        NATIVE_ADAPTER_VERSION,
        output_node=output_node,
        nodes=[_hashed_native_node(node) for node in nodes],
        input_contract=given_input,
        output_contract=given_output,
    )
    compensation = {node.compensates: node.id for node in nodes if node.kind == 'compensation'}
    writes = [node.id for node in nodes if node.is_write]
    return _build(
        meta,
        slug,
        nodes,
        NATIVE_ADAPTER_VERSION,
        input_contract=given_input
        if isinstance(given_input, dict)
        else _derived_contract('input', []),
        output_contract=given_output
        if isinstance(given_output, dict)
        else _derived_contract('output', ['output']),
        output_node_id=output_node,
        revision=revision,
        # A write node without a declared compensation does NOT make the graph resumable:
        # resuming a workflow that has written outside needs evidence first.
        resumable=all(node_id in compensation for node_id in writes),
        compensation=compensation,
    )


def compile_workflow(meta: JsonObject, slug: str) -> WorkflowGraph:
    """Pick the adapter from the file's format; the user does not have to say which."""
    if not _SLUG_RE.match(str(slug or '')):
        _fail(f'invalid_workflow_slug:{str(slug)[:40]}')
    native = isinstance((meta or {}).get('nodes'), list)
    return (compile_native_workflow if native else compile_legacy_workflow)(meta, slug)


def manifest_of(graph: WorkflowGraph, relative_path: str = '') -> JsonObject:
    """Registry manifest: metadata and contracts, WITHOUT the prompt bodies of the nodes."""
    manifest = {
        name: getattr(graph, name)
        for name in (
            'slug',
            'name',
            'description',
            'status',
            'revision',
            'source_hash',
            'adapter',
            'graph_version',
        )
    }
    manifest['node_count'] = len(graph.nodes)
    manifest['node_kinds'] = sorted({node.kind for node in graph.nodes})
    manifest['max_risk'] = graph.max_risk
    manifest['resumable'] = graph.resumable
    manifest['has_write_node'] = bool(graph.write_node_ids)
    manifest['nested_slugs'] = list(graph.nested_slugs)
    manifest['input_contract'] = graph.input_contract
    manifest['output_contract'] = graph.output_contract
    manifest['relative_path'] = str(relative_path or '')[:500]
    return manifest
