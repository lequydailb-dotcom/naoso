"""Phase 12: picking a model per step.

The hardest rule of spec section 9.3: never switch models just to save money when the switch
would lose a capability the step needs. Every guard below is also checked from the other side.
"""

import copy

import _paths  # noqa: E402,F401  (puts server/ on sys.path)

from model_router import ModelRouter, RouterPolicy, RoutingRequest, requirements_for


def rule(rule_id, provider, model, cost_in, cost_out, context=100_000, supports=(), **extra):
    """One model rule as the canary settings declare it."""
    return {
        'id': rule_id,
        'provider': provider,
        'model': model,
        'supports': list(supports),
        'context_window': context,
        'input_cost_per_million': cost_in,
        'output_cost_per_million': cost_out,
        **extra,
    }


CHEAP = rule('re', 'groq', 'llama-re', 0.05, 0.08)
STRONG = rule(
    'manh',
    'anthropic-api',
    'claude-manh',
    3.0,
    15.0,
    context=200_000,
    supports=('tools', 'vision', 'reasoning'),
)


def canary_settings(models=None, allocation=10_000, allow_downgrade=False):
    declared = [CHEAP, STRONG] if models is None else models
    canary = {
        'policy_version': 'test-router-v1',
        'allocation_basis_points': allocation,
        'allow_downgrade_on_risk': allow_downgrade,
        'models': declared,
    }
    return {'context_runtime': {'mode': 'canary', 'model_router_canary': canary}}


def router_for(settings=None):
    fixed = settings or canary_settings()
    return ModelRouter(lambda: fixed)


def router_with(*models, **options):
    return router_for(canary_settings(models=list(models), **options))


def request(input_tokens=100, output_tokens=100, **fields):
    return RoutingRequest(
        estimated_input_tokens=input_tokens, reserved_output_tokens=output_tokens, **fields
    )


# Capabilities are filtered first, price only comes after.


def test_a_cheaper_model_without_a_needed_capability_never_wins():
    """The central rule of section 9.3."""
    router = router_for()
    plain = router.route(request(1000, 500), 'sid')
    assert (plain.action, plain.model) == ('route', 'llama-re')

    # The cheap model has no tools, so it is ruled out although it costs 60 times less.
    needs_tools = requirements_for('model_step', needs_tools=True)
    with_tools = router.route(request(1000, 500, requires=needs_tools), 'sid')
    assert (with_tools.action, with_tools.model) == ('route', 'claude-manh')
    assert with_tools.rejected['re'].startswith('missing_capability:tools')


def test_vision_is_never_guessed_from_a_model_name():
    """A model that does not DECLARE vision never gets an image, however fancy its name."""
    fancy = rule('nghe-xin', 'openai', 'gpt-4o-super-vision-pro', 1.0, 2.0)
    needs_vision = requirements_for('model_step', needs_vision=True)
    decision = router_with(fancy).route(request(requires=needs_vision), 'sid')
    assert (decision.action, decision.reason) == ('keep', 'no_eligible_model')
    assert 'missing_capability:vision' in decision.rejected['nghe-xin']


def test_with_no_eligible_model_the_owner_choice_stays_and_the_bar_holds():
    everything = frozenset({'tools', 'vision', 'reasoning', 'parallel_tools'})
    decision = router_for().route(
        request(requires=everything),
        'sid',
        current_provider='groq',
        current_model='model-cua-user',
    )
    assert decision.action == 'keep'
    assert decision.reason == 'no_eligible_model'
    assert decision.model == 'model-cua-user'


# Data policy.


def test_the_data_class_applies_even_to_the_only_candidate():
    sensitive = request(100, 50, data_class='y-te')
    only = rule('duy-nhat', 'groq', 'llama-re', 0.01, 0.02)
    refused = router_with(only).route(sensitive, 'sid')
    assert refused.action == 'keep'
    assert 'data_class_not_allowed' in refused.rejected['duy-nhat']

    cleared = router_with({**only, 'data_classes': ['y-te']}).route(sensitive, 'sid')
    assert (cleared.action, cleared.model) == ('route', 'llama-re')


# The other hard limits.


def test_context_window_deadline_and_cost_are_hard_filters():
    router = router_for()
    oversized = router.route(request(150_000, 1000), 'sid')
    assert (oversized.action, oversized.model) == ('route', 'claude-manh')
    assert oversized.rejected['re'] == 'context_window_too_small'

    sluggish = rule('cham', 'groq', 'llama-cham', 0.01, 0.02, latency_hint_ms=9000)
    late = router_with(sluggish).route(request(10, 10, deadline_ms=2000), 'sid')
    assert late.action == 'keep'
    assert late.rejected['cham'] == 'latency_hint_exceeds_deadline'

    # It fits the context window but costs more than the step may spend.
    budgeted = request(100_000, 10_000, requires=frozenset({'tools'}), max_cost_usd=0.01)
    pricey = router.route(budgeted, 'sid')
    assert pricey.action == 'keep'
    assert pricey.rejected['manh'] == 'cost_above_step_budget'


def test_a_risky_step_is_not_downgraded_unless_the_operator_allows_it():
    weak = rule('re-yeu', 'groq', 'llama-re', 0.01, 0.02, supports=('tools',), downgrade=True)
    strong = rule(
        'manh', 'anthropic-api', 'claude-manh', 3.0, 15.0, context=200_000, supports=('tools',)
    )
    writing = request(requires=frozenset({'tools'}), risk='write')

    strict = router_with(weak, strong).route(writing, 'sid')
    assert strict.model == 'claude-manh'
    assert strict.rejected['re-yeu'] == 'downgrade_not_allowed_for_risky_step'

    # Only an explicit operator setting lets it go down.
    lenient = router_with(weak, strong, allow_downgrade=True).route(writing, 'sid')
    assert lenient.model == 'llama-re'


def test_ranking_is_stable_and_priority_beats_price():
    model_b = rule('b', 'groq', 'm-b', 1.0, 1.0, context=10_000)
    model_a = rule('a', 'groq', 'm-a', 1.0, 1.0, context=10_000)
    router = router_with(model_b, model_a)
    same = request()
    # Equal prices are broken by id, the same way on every call.
    assert router.route(same, 'sid').model == 'm-a'
    assert {router.route(same, 'sid').model for _ in range(5)} == {'m-a'}

    preferred = router_with({**model_b, 'priority': 5}, model_a)
    assert preferred.route(same, 'sid').model == 'm-b'


def test_already_being_on_the_best_model_is_a_keep():
    decision = router_for().route(
        request(), 'sid', current_provider='groq', current_model='llama-re'
    )
    assert (decision.action, decision.reason) == ('keep', 'already_on_best_model')


# Missing declarations fail closed.


def test_rules_without_a_real_price_or_context_are_dropped():
    priced = {'input_cost_per_million': 1.0, 'output_cost_per_million': 1.0}
    no_price = {'id': 'x', 'provider': 'groq', 'model': 'm', 'context_window': 1000}
    no_context = {'id': 'x', 'provider': 'groq', 'model': 'm', **priced}
    no_provider = {'id': 'x', 'provider': '', 'model': 'm', 'context_window': 1000, **priced}
    for incomplete in (no_price, no_context, no_provider):
        policy = RouterPolicy.from_settings(canary_settings(models=[incomplete]))
        assert policy.candidates == (), incomplete
    decision = router_with(no_price).route(RoutingRequest(), 'sid', current_model='cua-user')
    assert (decision.action, decision.reason) == ('keep', 'no_model_rules_declared')


def default_settings():
    import config as cfgmod

    return copy.deepcopy(cfgmod._DEFAULT)


def test_the_shipped_defaults_never_route():
    settings = default_settings()
    policy = RouterPolicy.from_settings(settings)
    assert policy.allocation_basis_points == 0
    assert policy.candidates == ()
    decision = ModelRouter(lambda: settings).route(
        RoutingRequest(), 'phiên bất kỳ', 'groq', 'llama-3.3'
    )
    assert (decision.action, decision.model) == ('keep', 'llama-3.3')


def test_broken_settings_keep_the_current_model():
    for broken in (
        {'context_runtime': 'off'},
        {'context_runtime': {'model_router_canary': 5}},
        {},
        None,
    ):
        decision = ModelRouter(lambda: broken).route(RoutingRequest(), 'sid', 'groq', 'llama-3.3')
        assert (decision.action, decision.model) == ('keep', 'llama-3.3')


# Wiring into a workflow step.


def bare_canary(*models, allocation=10_000):
    canary = {'allocation_basis_points': allocation, 'models': list(models)}
    return {'context_runtime': {'mode': 'canary', 'model_router_canary': canary}}


def step_model(settings, prompt='prompt ngắn'):
    import main

    router = main.model_router.ModelRouter(lambda: settings)
    return main._route_step_model(router, prompt, 'sonnet', 'sid')


def test_a_provider_the_workflow_engine_cannot_reach_is_never_picked(monkeypatch):
    """The router may declare an API model, but the workflow engine only runs CLIs.

    Quietly using that model would run another model than the one decided.
    """
    import main

    settings = bare_canary(rule('api', 'groq', 'llama-3.3', 0.1, 0.2, supports=('tools',)))
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: settings)
    model, reason = step_model(settings)
    assert model == 'sonnet', "the agent's model stays"
    assert reason == 'provider_not_reachable_from_workflow_engine'


def test_a_reachable_cli_model_is_applied():
    cli_rule = rule('cli', 'anthropic-cli', 'opus', 1.0, 2.0, context=200_000, supports=('tools',))
    model, _reason = step_model(bare_canary(cli_rule))
    assert model == 'opus'


def test_a_codex_route_to_a_non_codex_model_is_refused():
    odd = rule('codex', 'codex', 'claude-sonnet-4', 1.0, 2.0, supports=('tools',))
    model, reason = step_model(bare_canary(odd))
    assert model == 'sonnet'
    assert reason == 'routed_model_not_valid_for_codex'


def test_a_router_error_keeps_the_agent_model():
    import main

    class FailingRouter:
        def route(self, *args, **kwargs):
            raise RuntimeError('router hỏng')

    model, reason = main._route_step_model(FailingRouter(), 'prompt', 'sonnet', 'sid')
    assert (model, reason) == ('sonnet', '')


def test_the_defaults_leave_every_workflow_step_on_the_agent_model():
    model, reason = step_model(default_settings())
    assert (model, reason) == ('sonnet', 'mode_not_canary')


def test_a_long_prompt_never_lands_on_a_small_context_model():
    """The context window filter only works when it is GIVEN the real size."""
    # The window has to be bigger than the output reserve (4000); otherwise not even an empty
    # prompt would fit, and the fixture would be measuring something else.
    small = rule(
        'nho', 'anthropic-cli', 'cua-so-nho', 0.01, 0.02, context=12_000, supports=('tools',)
    )
    settings = bare_canary(small)

    short_model, _ = step_model(settings, 'ngắn')
    assert short_model == 'cua-so-nho', 'a short prompt fits'

    long_model, reason = step_model(settings, 'x' * 200_000)
    assert long_model == 'sonnet', "a long prompt keeps the agent's model"
    assert reason == 'no_eligible_model'


if __name__ == '__main__':
    import sys

    import pytest

    sys.exit(pytest.main([__file__, '-q']))
