"""HTTP routes the owner uses to put improvements into service and take them out again.

Covered here: skill activations (M2E), canaries (M3), routing descriptions (M4), agent procedures (M5),
bundles (M6), Team trials and recipe transfers (M7), governance plus export and import (M8), self-learning
runs, and automatic learning from chat.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from dataclasses import dataclass
from typing import Callable

from fastapi import Request

from improvement_api import _body, _error
from improvement_blobs import AssetUnavailable
from improvement_store import ConflictError, SchemaError
from resonance_store import Principal

# Failures a route turns into a JSON error instead of a 500.
_ERRORS = (ValueError, PermissionError, AssetUnavailable, SchemaError, OSError, sqlite3.Error)

# Which engines see an applied skill overlay: the in-process naota_use_skill of the API engines in the
# assistant's own dashboard chat. CLI engines read .claude/skills by themselves.
_COVERAGE = {
    'served': ['api_engines'],
    'not_served': ['claude_code', 'codex', 'grok', 'antigravity'],
}
# An agent procedure is prompt text, so every engine receives it on the surfaces the owner picked. Goals and
# customer chatbots never load the assistant prompt, so they are out.
_AGENT_COVERAGE = {
    'served': ['dm', 'team', 'kanban', 'workflow'],
    'not_served': ['goals', 'chatbots'],
}
_ROUTING_COVERAGE = {
    'served': ['main_chat_api_engines'],
    'not_served': ['assistant_chats', 'claude_code', 'codex'],
}
_AUTO_LEARNING_RUN = re.compile(r'alr_[0-9a-f]{16}')


@dataclass
class ActivationApiDeps:
    # Factory of the write store's improvement_activation.Activations.
    activations: Callable
    resolve_brain: Callable[[str], str]
    # Returns the installed read store, or None on a fresh install (nothing to list yet).
    read_store: Callable = lambda: True
    # request -> a denial Response, or None when the caller holds an owner browser session.
    owner_session: Callable = lambda request: None
    # The remaining factories all work over the same write store; None turns the feature off.
    canaries: Callable = None  # improvement_canary.Canaries (M3)
    routing: Callable = None  # improvement_routing.Routing (M4)
    agents: Callable = None  # improvement_agent.AgentProcedures (M5)
    # agent_key -> open agent_review ideas (drafts) of that assistant.
    review_proposals: Callable = lambda agent_key: []
    bundles: Callable = None  # improvement_bundle.Bundles (M6)
    team_trials: Callable = None  # improvement_team.TeamTrials (M7)
    recipe_transfers: Callable = None  # improvement_team.RecipeTransfers (M7)
    governance: Callable = None  # improvement_library.Governance (M8)
    imports: Callable = None  # improvement_library.Imports (M8)
    export: Callable = None  # (principal, procedure_ids) -> package (M8)
    loop_runs: Callable = None  # improvement_loop_runs.LoopRuns (self-learning runs)
    auto_learning: Callable = None  # auto_learning.AutoLearner (learning from chat on its own)


def _fail(error):
    """JSON error for a caught failure. Losing a unique-pointer race means someone else changed the
    version first (a conflict); any other SQLite error means storage is unavailable."""
    if isinstance(error, sqlite3.IntegrityError):
        return _error(ConflictError('activation_scope_busy'))
    if isinstance(error, sqlite3.Error):
        return _error(OSError('storage_unavailable'))
    return _error(error)


def _refuse(reason: str):
    """A fresh-install answer that is an error rather than an empty list."""

    def answer():
        raise PermissionError(reason)

    return answer


def _empty(**fields):
    """A fresh-install answer: `ok` plus the given empty fields."""
    return lambda: {'ok': True, **fields}


def register(app, deps: ActivationApiDeps):
    async def owner(brain: str):
        root = await asyncio.to_thread(deps.resolve_brain, brain)
        return Principal('owner', 'owner', root)

    async def nothing_installed() -> bool:
        return await asyncio.to_thread(deps.read_store) is None

    async def service(factory, label):
        """Build one store service off the loop. A switched-off feature answers "<label>_unavailable";
        `label` None means the factory is mandatory and never checked."""
        if factory is None and label is not None:
            raise PermissionError(f'{label}_unavailable')
        return await asyncio.to_thread(factory)

    async def shielded(work):
        try:
            return await work()
        except _ERRORS as error:
            return _fail(error)

    async def not_bundled(principal, kind, pointer_id):
        # M6: a bundle member only leaves service together with its bundle, so state is never half new.
        if deps.bundles is None or await nothing_installed():
            return
        bundle_service = await asyncio.to_thread(deps.bundles)
        if await asyncio.to_thread(bundle_service.member_of, principal, kind, pointer_id):
            raise ConflictError('bundle_member_revert_with_bundle')

    def owner_read(brain, factory, label, when_empty, read):
        """A GET for the owner: resolve the brain, answer `when_empty()` on a fresh install (skipped when
        None), build the service, then `read(service, principal)`."""

        async def work():
            principal = await owner(brain)
            if when_empty is not None and await nothing_installed():
                return when_empty()
            return await read(await service(factory, label), principal)

        return shielded(work)

    def owner_write(request, brain, required, factory, label, call, optional=None, before=None):
        """A POST for the owner: browser-session check, brain, body fields, optional `before(principal)`
        guard, service, then `call(service, principal, data)` on a worker thread."""

        async def work():
            denied = deps.owner_session(request)
            if denied is not None:
                return denied
            principal = await owner(brain)
            data = await _body(request, required, optional)
            if before is not None:
                await before(principal)
            target = await service(factory, label)
            return await asyncio.to_thread(call, target, principal, data)

        return shielded(work)

    def run_id_guard(run_id):
        async def check(_principal):
            if not _AUTO_LEARNING_RUN.fullmatch(run_id):
                raise ValueError('invalid_run')

        return check

    # ---- skill activations (M2E) -------------------------------------------------------------

    @app.get('/improvement-activations')
    async def activation_list(brain: str = 'brain', target_id: str | None = None):
        async def read(activations, principal):
            # Reconcile first: the owner then sees the pointer the next turn will actually use.
            await asyncio.to_thread(activations.reconcile, principal)
            rows = await asyncio.to_thread(activations.list, principal, target_id=target_id)
            return {'ok': True, 'activations': rows, 'coverage': _COVERAGE}

        # A fresh install must not create the runtime database just to report "nothing applied".
        return await owner_read(
            brain, deps.activations, None, _empty(activations=[], coverage=_COVERAGE), read
        )

    @app.post('/improvement-activations')
    async def activation_apply(request: Request, brain: str = 'brain'):
        def call(activations, principal, data):
            applied = activations.apply(
                principal,
                data['candidate_id'],
                data['agent_slug'],
                event_key=data['event_key'],
                allocation_pct=data.get('allocation_pct'),
            )
            return {'ok': True, 'activation': applied}

        fields = {'candidate_id', 'agent_slug', 'event_key'}
        return await owner_write(
            request, brain, fields, deps.activations, None, call, optional={'allocation_pct'}
        )

    @app.post('/improvement-activations/{activation_id}/revert')
    async def activation_revert(activation_id: str, request: Request, brain: str = 'brain'):
        def call(activations, principal, data):
            reverted = activations.revert(
                principal,
                activation_id,
                expected_generation=data['expected_generation'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'activation': reverted}

        async def guard(principal):
            await not_bundled(principal, 'skill', activation_id)

        return await owner_write(
            request,
            brain,
            {'expected_generation', 'event_key'},
            deps.activations,
            None,
            call,
            before=guard,
        )

    # ---- canaries and automatic scopes (M3) --------------------------------------------------

    @app.get('/improvement-canaries/{activation_id}')
    async def canary_summary(activation_id: str, brain: str = 'brain'):
        async def read(canaries, principal):
            summary = await asyncio.to_thread(canaries.summary, principal, activation_id)
            return {'ok': True, 'canary': summary}

        return await owner_read(brain, deps.canaries, 'canary', _refuse('canary_unavailable'), read)

    @app.get('/improvement-pilot-reports/{report_id}')
    async def pilot_report(report_id: str, brain: str = 'brain'):
        async def read(canaries, principal):
            report = await asyncio.to_thread(canaries.pilot_report, principal, report_id)
            return {'ok': True, 'pilot': report}

        return await owner_read(brain, deps.canaries, 'canary', _refuse('report_unavailable'), read)

    @app.post('/improvement-canaries/{activation_id}/verdicts')
    async def canary_verdict(activation_id: str, request: Request, brain: str = 'brain'):
        def call(canaries, principal, data):
            verdict = canaries.verdict(
                principal,
                activation_id,
                data['session_id'],
                data['message_id'],
                data['verdict'],
                reason=data.get('reason', ''),
                event_key=data['event_key'],
            )
            return {'ok': True, 'verdict': verdict}

        fields = {'session_id', 'message_id', 'verdict', 'event_key'}
        return await owner_write(
            request, brain, fields, deps.canaries, 'canary', call, optional={'reason'}
        )

    @app.post('/improvement-canaries/{activation_id}/promote')
    async def canary_promote(activation_id: str, request: Request, brain: str = 'brain'):
        def call(canaries, principal, data):
            promoted = canaries.promote(
                principal,
                activation_id,
                expected_generation=data['expected_generation'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'canary': promoted}

        fields = {'expected_generation', 'event_key'}
        return await owner_write(
            request, brain, fields, deps.canaries, 'canary', call, optional=set()
        )

    @app.get('/improvement-auto-scopes')
    async def auto_scopes(brain: str = 'brain', target_id: str | None = None):
        async def read(canaries, principal):
            grants = await asyncio.to_thread(canaries.grants, principal, target_id=target_id)
            return {'ok': True, 'grants': grants}

        return await owner_read(brain, deps.canaries, 'canary', _empty(grants=[]), read)

    @app.post('/improvement-auto-scopes')
    async def auto_scope_grant(request: Request, brain: str = 'brain'):
        def call(canaries, principal, data):
            granted = canaries.grant(
                principal,
                data['target_id'],
                data['agent_slug'],
                data['allocation_pct'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'grant': granted}

        fields = {'target_id', 'agent_slug', 'allocation_pct', 'event_key'}
        return await owner_write(
            request, brain, fields, deps.canaries, 'canary', call, optional=set()
        )

    @app.post('/improvement-auto-scopes/{grant_id}/revoke')
    async def auto_scope_revoke(grant_id: str, request: Request, brain: str = 'brain'):
        def call(canaries, principal, data):
            revoked = canaries.revoke_grant(
                principal,
                grant_id,
                expected_generation=data['expected_generation'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'grant': revoked}

        fields = {'expected_generation', 'event_key'}
        return await owner_write(
            request, brain, fields, deps.canaries, 'canary', call, optional=set()
        )

    # ---- routing descriptions (M4) -----------------------------------------------------------

    @app.get('/improvement-routing')
    async def routing_list(target_id: str, brain: str = 'brain'):
        async def read(routing, principal):
            await asyncio.to_thread(routing.reconcile, principal)
            candidates = await asyncio.to_thread(routing.candidates, principal, target_id=target_id)
            overlays = await asyncio.to_thread(routing.overlays, principal, target_id=target_id)
            return {
                'ok': True,
                'candidates': candidates,
                'overlays': overlays,
                'coverage': _ROUTING_COVERAGE,
            }

        return await owner_read(
            brain, deps.routing, 'routing', _empty(candidates=[], overlays=[]), read
        )

    @app.post('/improvement-routing/evaluate')
    async def routing_evaluate(request: Request, brain: str = 'brain'):
        def call(routing, principal, data):
            evaluation = routing.evaluate(
                principal,
                data['target_id'],
                data['description'],
                data['cases'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'routing': evaluation}

        fields = {'target_id', 'description', 'cases', 'event_key'}
        return await owner_write(request, brain, fields, deps.routing, 'routing', call)

    @app.post('/improvement-routing/{candidate_id}/apply')
    async def routing_apply(candidate_id: str, request: Request, brain: str = 'brain'):
        def call(routing, principal, data):
            overlay = routing.apply(principal, candidate_id, event_key=data['event_key'])
            return {'ok': True, 'overlay': overlay}

        return await owner_write(request, brain, {'event_key'}, deps.routing, 'routing', call)

    @app.post('/improvement-routing-overlays/{overlay_id}/revert')
    async def routing_revert(overlay_id: str, request: Request, brain: str = 'brain'):
        def call(routing, principal, data):
            overlay = routing.revert(
                principal,
                overlay_id,
                expected_generation=data['expected_generation'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'overlay': overlay}

        fields = {'expected_generation', 'event_key'}
        return await owner_write(request, brain, fields, deps.routing, 'routing', call)

    # ---- agent procedures (M5) ---------------------------------------------------------------

    @app.get('/improvement-agent-procedures')
    async def agent_procedure_list(agent: str, brain: str = 'brain'):
        async def read(procedures_service, principal):
            await asyncio.to_thread(procedures_service.reconcile, principal)
            procedures = await asyncio.to_thread(procedures_service.procedures, principal, agent)
            agent_keys = {row['agent_key'] for row in procedures}
            every_overlay = await asyncio.to_thread(procedures_service.overlays, principal)
            overlays = [row for row in every_overlay if row['agent_key'] in agent_keys]
            agent_key = await asyncio.to_thread(procedures_service.key, principal, agent)
            proposals = []
            if agent_key:
                proposals = await asyncio.to_thread(deps.review_proposals, agent_key)
            return {
                'ok': True,
                'procedures': procedures,
                'overlays': overlays,
                'review_proposals': proposals,
                'coverage': _AGENT_COVERAGE,
            }

        when_empty = _empty(
            procedures=[], overlays=[], review_proposals=[], coverage=_AGENT_COVERAGE
        )
        return await owner_read(brain, deps.agents, 'agent_procedures', when_empty, read)

    @app.post('/improvement-agent-procedures')
    async def agent_procedure_stage(request: Request, brain: str = 'brain'):
        def call(procedures_service, principal, data):
            staged = procedures_service.stage(
                principal, data['agent'], data['text'], event_key=data['event_key']
            )
            return {'ok': True, 'procedure': staged}

        fields = {'agent', 'text', 'event_key'}
        return await owner_write(request, brain, fields, deps.agents, 'agent_procedures', call)

    @app.post('/improvement-agent-procedures/{procedure_id}/apply')
    async def agent_procedure_apply(procedure_id: str, request: Request, brain: str = 'brain'):
        def call(procedures_service, principal, data):
            overlay = procedures_service.apply(
                principal,
                procedure_id,
                data['surfaces'],
                owner_confirmed=data['owner_confirmed'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'overlay': overlay}

        fields = {'surfaces', 'owner_confirmed', 'event_key'}
        return await owner_write(request, brain, fields, deps.agents, 'agent_procedures', call)

    @app.post('/improvement-agent-overlays/{overlay_id}/revert')
    async def agent_overlay_revert(overlay_id: str, request: Request, brain: str = 'brain'):
        async def bundle_check():
            denied = deps.owner_session(request)
            if denied is not None:
                return denied
            await not_bundled(await owner(brain), 'procedure', overlay_id)
            return None

        stopped = await shielded(bundle_check)
        if stopped is not None:
            return stopped

        def call(procedures_service, principal, data):
            overlay = procedures_service.revert(
                principal,
                overlay_id,
                expected_generation=data['expected_generation'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'overlay': overlay}

        fields = {'expected_generation', 'event_key'}
        return await owner_write(request, brain, fields, deps.agents, 'agent_procedures', call)

    # ---- bundles (M6) ------------------------------------------------------------------------

    @app.get('/improvement-agent-bundles')
    async def bundle_list(agent: str, brain: str = 'brain'):
        async def read(bundles, principal):
            await asyncio.to_thread(bundles.reconcile, principal)
            procedures_service = await service(deps.agents, 'agent_procedures')
            agent_key = await asyncio.to_thread(procedures_service.key, principal, agent)
            rows = []
            if agent_key:
                rows = await asyncio.to_thread(bundles.list, principal, agent_key=agent_key)
            return {'ok': True, 'bundles': rows}

        return await owner_read(brain, deps.bundles, 'bundles', _empty(bundles=[]), read)

    @app.post('/improvement-agent-bundles')
    async def bundle_apply(request: Request, brain: str = 'brain'):
        def call(bundles, principal, data):
            bundle = bundles.apply(
                principal,
                data['agent'],
                data['manifest'],
                owner_confirmed=data['owner_confirmed'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'bundle': bundle}

        fields = {'agent', 'manifest', 'owner_confirmed', 'event_key'}
        return await owner_write(request, brain, fields, deps.bundles, 'bundles', call)

    @app.post('/improvement-agent-bundles/{bundle_id}/revert')
    async def bundle_revert(bundle_id: str, request: Request, brain: str = 'brain'):
        def call(bundles, principal, data):
            bundle = bundles.revert(
                principal,
                bundle_id,
                expected_generation=data['expected_generation'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'bundle': bundle}

        fields = {'expected_generation', 'event_key'}
        return await owner_write(request, brain, fields, deps.bundles, 'bundles', call)

    # ---- Team trials and recipe transfers (M7) -----------------------------------------------

    @app.post('/improvement-team-pins')
    async def team_pin(request: Request, brain: str = 'brain'):
        def call(trials, principal, data):
            pinned = trials.pin(
                principal,
                data['team_id'],
                task_id=data.get('task_id', ''),
                event_key=data['event_key'],
            )
            return {'ok': True, 'pin': pinned}

        return await owner_write(
            request,
            brain,
            {'team_id', 'event_key'},
            deps.team_trials,
            'team_trials',
            call,
            optional={'task_id'},
        )

    @app.get('/improvement-team-trials')
    async def team_trial_list(team_id: str, brain: str = 'brain'):
        async def read(trials, principal):
            return {
                'ok': True,
                'trials': await asyncio.to_thread(trials.trials, principal, team_id),
            }

        return await owner_read(brain, deps.team_trials, 'team_trials', _empty(trials=[]), read)

    @app.post('/improvement-team-trials')
    async def team_trial_record(request: Request, brain: str = 'brain'):
        def call(trials, principal, data):
            recorded = trials.record(
                principal,
                data['baseline_pin_id'],
                data['candidate_pin_id'],
                data['change'],
                data['arms'],
                event_key=data['event_key'],
            )
            return {'ok': True, 'trial': recorded}

        fields = {'baseline_pin_id', 'candidate_pin_id', 'change', 'arms', 'event_key'}
        return await owner_write(request, brain, fields, deps.team_trials, 'team_trials', call)

    @app.get('/improvement-recipe-transfers')
    async def recipe_transfer_list(kind: str, ref: str, brain: str = 'brain'):
        async def read(transfers, principal):
            target = {'kind': kind, 'ref': ref}
            found = await asyncio.to_thread(transfers.for_target, principal, target)
            return {'ok': True, 'transfers': found}

        return await owner_read(
            brain, deps.recipe_transfers, 'recipe_transfers', _empty(transfers=[]), read
        )

    @app.post('/improvement-recipe-transfers')
    async def recipe_transfer_propose(request: Request, brain: str = 'brain'):
        def call(transfers, principal, data):
            proposed = transfers.propose(
                principal, data['recipe_id'], data['target'], event_key=data['event_key']
            )
            return {'ok': True, 'transfer': proposed}

        fields = {'recipe_id', 'target', 'event_key'}
        return await owner_write(
            request, brain, fields, deps.recipe_transfers, 'recipe_transfers', call
        )

    # ---- governance (M8): every live improvement, and one switch that pauses them all (spec 18.2)

    @app.get('/improvement-governance')
    async def governance_view(brain: str = 'brain'):
        async def read(governance, principal):
            await asyncio.to_thread(governance.reconcile, principal)
            live = await asyncio.to_thread(governance.live, principal)
            grants = await asyncio.to_thread(governance.grants, principal)
            return {'ok': True, 'live': live, 'grants': grants}

        return await owner_read(brain, deps.governance, 'governance', _empty(live=[]), read)

    @app.post('/improvement-governance/suspend-all')
    async def governance_suspend_all(request: Request, brain: str = 'brain'):
        def call(governance, principal, data):
            return {'ok': True, **governance.suspend_all(principal, event_key=data['event_key'])}

        return await owner_write(request, brain, {'event_key'}, deps.governance, 'governance', call)

    @app.post('/improvement-export')
    async def improvement_export(request: Request, brain: str = 'brain'):
        async def work():
            denied = deps.owner_session(request)
            if denied is not None:
                return denied
            principal = await owner(brain)
            data = await _body(request, {'procedure_ids', 'event_key'})
            if deps.export is None:
                raise PermissionError('export_unavailable')
            package = await asyncio.to_thread(deps.export, principal, data['procedure_ids'])
            return {'ok': True, 'package': package}

        return await shielded(work)

    # ---- self-learning runs: started by the owner for a user skill with examples; nothing
    # changes until Apply.

    @app.get('/improvement-loops')
    async def loop_status(slug: str, brain: str = 'brain'):
        async def read(runs, principal):
            return {'ok': True, **await asyncio.to_thread(runs.status, principal.brain_id, slug)}

        return await owner_read(brain, deps.loop_runs, 'loop_runs', None, read)

    @app.post('/improvement-loops')
    async def loop_start(request: Request, brain: str = 'brain'):
        def call(runs, principal, data):
            started = runs.start(principal.brain_id, data['slug'], event_key=data['event_key'])
            return {'ok': True, 'run': started}

        return await owner_write(
            request, brain, {'slug', 'event_key'}, deps.loop_runs, 'loop_runs', call
        )

    @app.get('/improvement-loops/{run_id}')
    async def loop_get(run_id: str, brain: str = 'brain'):
        async def read(runs, principal):
            return {
                'ok': True,
                'run': await asyncio.to_thread(runs.get, principal.brain_id, run_id),
            }

        return await owner_read(brain, deps.loop_runs, 'loop_runs', None, read)

    @app.post('/improvement-loops/{run_id}/cancel')
    async def loop_cancel(run_id: str, request: Request, brain: str = 'brain'):
        def call(runs, principal, _data):
            return {'ok': True, 'run': runs.cancel(principal.brain_id, run_id)}

        return await owner_write(request, brain, {'event_key'}, deps.loop_runs, 'loop_runs', call)

    @app.post('/improvement-loops/{run_id}/apply')
    async def loop_apply(run_id: str, request: Request, brain: str = 'brain'):
        def call(runs, principal, _data):
            return {'ok': True, 'applied': runs.apply(principal.brain_id, run_id)}

        return await owner_write(request, brain, {'event_key'}, deps.loop_runs, 'loop_runs', call)

    # ---- learning from chat: what Naota changed by itself, and how to undo it -----------------

    @app.get('/auto-learning')
    async def auto_learning_view(brain: str = 'brain'):
        async def read(learner, principal):
            history = await asyncio.to_thread(learner.history, principal.brain_id)
            stats = await asyncio.to_thread(learner.stats, principal.brain_id)
            return {'ok': True, 'history': history, 'stats': stats}

        return await owner_read(brain, deps.auto_learning, 'auto_learning', None, read)

    @app.post('/auto-learning/{run_id}/apply')
    async def auto_learning_apply(run_id: str, request: Request, brain: str = 'brain'):
        def call(learner, principal, _data):
            return {'ok': True, **learner.apply_proposal(principal.brain_id, run_id)}

        return await owner_write(
            request,
            brain,
            {'event_key'},
            deps.auto_learning,
            'auto_learning',
            call,
            before=run_id_guard(run_id),
        )

    @app.post('/auto-learning/{run_id}/undo')
    async def auto_learning_undo(run_id: str, request: Request, brain: str = 'brain'):
        def call(learner, principal, _data):
            return {'ok': True, **learner.undo(principal.brain_id, run_id)}

        return await owner_write(
            request,
            brain,
            {'event_key'},
            deps.auto_learning,
            'auto_learning',
            call,
            before=run_id_guard(run_id),
        )

    # ---- imports (M8) ------------------------------------------------------------------------

    @app.get('/improvement-imports')
    async def import_list(brain: str = 'brain'):
        async def read(imports, principal):
            return {'ok': True, 'imports': await asyncio.to_thread(imports.list, principal)}

        return await owner_read(brain, deps.imports, 'imports', _empty(imports=[]), read)

    @app.post('/improvement-imports')
    async def import_stage(request: Request, brain: str = 'brain'):
        def call(imports, principal, data):
            staged = imports.stage(principal, data['package'], event_key=data['event_key'])
            return {'ok': True, 'items': staged}

        return await owner_write(
            request, brain, {'package', 'event_key'}, deps.imports, 'imports', call
        )

    return deps
