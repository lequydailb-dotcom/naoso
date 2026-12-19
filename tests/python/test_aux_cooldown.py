"""After a background link fails it rests for a while before it is put first again.

    python tests/run.py aux_cooldown

Offline. Without the rest period every background job paid again for the same dead model, and a
504 can take 15 seconds to come back. A resting link is moved to the END of the chain rather than
dropped, so the job still runs when every other link fails too."""

import _paths  # noqa: F401  (adds server/ to sys.path)
import asyncio
import os
import tempfile
import time
import unittest

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-auxcool-'))

import aux_engine  # noqa: E402
import model_routing  # noqa: E402
import plan_limits  # noqa: E402

DONE = {'type': 'final', 'content': 'ok'}


def failure(text):
    return {'type': 'error', 'content': text}


class StubLink:
    """One engine in the fallback chain: replays fixed events and counts how often it ran."""

    def __init__(self, provider, model='m', events=None):
        self.provider = provider
        self.model = model
        self.events = list(events or [])
        self.ran = 0  # how many times query() was entered

    def is_available(self):
        return True

    def reset_session(self):
        return None

    async def query(self, _prompt):
        self.ran += 1
        for event in self.events:
            yield event


def run_chain(*links):
    chain = aux_engine._FallbackChain(list(links))

    async def drain():
        return [event async for event in chain.query('job')]

    return asyncio.run(drain())


class ErrorClassTests(unittest.TestCase):
    def test_each_error_kind_gets_its_rest_period(self):
        expected_rest = (
            ('HTTP 429 Too Many Requests', aux_engine.COOLDOWN_QUOTA_S),
            ("You've hit your usage limit", aux_engine.COOLDOWN_QUOTA_S),
            ('503 UNAVAILABLE', aux_engine.COOLDOWN_DOWN_S),
            ('ReadTimeout: timed out', aux_engine.COOLDOWN_DOWN_S),
            ('404 model not found', aux_engine.COOLDOWN_ACCESS_S),
            ('401 invalid api key', aux_engine.COOLDOWN_ACCESS_S),
            ('tool naota_read_file failed: no such file', 0.0),
        )
        for message, seconds in expected_rest:
            self.assertEqual(aux_engine.cooldown_for(message), seconds)

    def test_a_stated_retry_time_overrides_the_class(self):
        for message, seconds in (
            ('429, Retry-After: 42', 42.0),
            ('Rate limit reached. Please try again in 2m', 120.0),
            ('try again in 900ms', 1.0),
        ):
            self.assertEqual(aux_engine.cooldown_for(message), seconds)


class FreshCooldowns(unittest.TestCase):
    """Every test starts with no link resting."""

    def setUp(self):
        super().setUp()
        aux_engine._COOLDOWN.clear()


class ChainTests(FreshCooldowns):
    def test_a_failed_link_rests_at_the_back(self):
        dead = StubLink('gemini', events=[failure('503 UNAVAILABLE')])
        healthy = StubLink('openrouter', events=[DONE])
        run_chain(dead, healthy)
        self.assertEqual((dead.ran, healthy.ran), (1, 1))
        dead_again = StubLink('gemini', events=[failure('503 UNAVAILABLE')])
        healthy_again = StubLink('openrouter', events=[DONE])
        events = run_chain(dead_again, healthy_again)
        self.assertEqual(events[-1], DONE)
        self.assertEqual(dead_again.ran, 0, 'the resting model is not tried first again')
        self.assertEqual(healthy_again.ran, 1)

    def test_when_all_rest_the_earliest_to_wake_goes_first(self):
        run_chain(
            StubLink('gemini', events=[failure('429 quota')]),
            StubLink('groq', events=[failure('503 unavailable')]),
        )
        gemini = StubLink('gemini', events=[DONE])
        groq = StubLink('groq', events=[DONE])
        events = run_chain(groq, gemini)
        self.assertEqual(events[-1], DONE)
        self.assertEqual(
            (gemini.ran, groq.ran), (1, 0), 'gemini wakes in 5 min, groq in 30: gemini goes first'
        )

    def test_a_success_ends_the_rest(self):
        run_chain(
            StubLink('gemini', events=[failure('429')]), StubLink('openrouter', events=[DONE])
        )
        self.assertTrue(aux_engine._COOLDOWN)
        run_chain(StubLink('openrouter', events=[DONE]), StubLink('gemini', events=[DONE]))
        run_chain(StubLink('gemini', events=[DONE]))
        self.assertNotIn('gemini:m', aux_engine._COOLDOWN, 'a link that works again stops resting')

    def test_an_unrelated_error_causes_no_rest(self):
        run_chain(
            StubLink('gemini', events=[failure('tool failed')]),
            StubLink('openrouter', events=[DONE]),
        )
        self.assertNotIn('gemini:m', aux_engine._COOLDOWN)

    def test_a_link_without_identity_never_rests(self):
        class Anonymous(StubLink):
            """No provider, no class name the router knows."""

        nameless = Anonymous(None, events=[failure('503')])
        nameless.provider = None
        run_chain(nameless, StubLink('openrouter', events=[DONE]))
        self.assertEqual(list(aux_engine._COOLDOWN), [])


# The router spots a plan link by its class name, so these stand-ins carry the real names.
class CodexCLI(StubLink):
    def __init__(self, events=None):
        super().__init__(None, events=events)


class GrokCLI(CodexCLI):
    """Same as the Codex stand-in, only the class name differs."""


USAGE_LIMIT = "You've hit your usage limit. Upgrade to Pro or try again at 8:42 AM."


# Issue 1334: when a background job is refused for plan quota the usage ring must go red, exactly
# as for a refused chat turn. Only the chat path used to record it, so background work could empty
# a plan while the ring still showed green.
class PlanLimitTests(FreshCooldowns):
    def setUp(self):
        super().setUp()
        plan_limits._file().unlink(missing_ok=True)

    def test_a_refused_plan_link_turns_the_ring_red(self):
        started = time.time()
        events = run_chain(
            CodexCLI(events=[failure(USAGE_LIMIT)]), StubLink('openrouter', events=[DONE])
        )
        self.assertEqual(events[-1], DONE, 'the next link still runs the job')
        codex = plan_limits.doc().get('codex') or {}
        self.assertIn('het', codex, 'the refusal is recorded for the ring')
        self.assertEqual((codex['muc'], codex['max']), ('bad', 100))
        self.assertGreater(codex['het']['reset'], started, 'with the reset time the plan stated')
        self.assertTrue(
            plan_limits.side_pause('openai-oauth')['paused'], "and Naota's own work waits"
        )

    def test_an_error_flagged_final_counts_as_a_refusal(self):
        refusal = {
            'type': 'final',
            'is_error': True,
            'content': "You've hit your limit · resets 1:50am (Asia/Bangkok)",
        }
        claude_link = StubLink(None, events=[refusal])
        claude_link.account_provider = 'anthropic-cli'
        claude_link.account_id = 'acc2'
        try:
            run_chain(claude_link, StubLink('openrouter', events=[DONE]))
        finally:
            model_routing.clear_rest('anthropic-cli', 'acc2')
        self.assertIn('het', plan_limits.doc().get('claude') or {})

    def test_plain_grok_quota_words_count(self):
        run_chain(
            GrokCLI(events=[failure('xAI API error 429 Too Many Requests')]),
            StubLink('openrouter', events=[DONE]),
        )
        self.assertIn('het', plan_limits.doc().get('grok') or {})

    def test_api_keys_and_unrelated_errors_record_nothing(self):
        run_chain(
            StubLink('groq', events=[failure('429 quota exceeded')]),
            CodexCLI(events=[failure('tool naota_read_file failed: no such file')]),
            CodexCLI(events=[failure('503 UNAVAILABLE')]),
            StubLink('openrouter', events=[DONE]),
        )
        self.assertEqual(
            set(plan_limits.doc().values()),
            {None},
            'an API key has no plan, a broken tool is no refusal',
        )

    def test_a_failing_meter_never_breaks_routing(self):
        def disk_full(*_args, **_kwargs):
            raise RuntimeError('disk full')

        real_record = plan_limits.ghi_het
        plan_limits.ghi_het = disk_full
        try:
            fallback = StubLink('openrouter', events=[DONE])
            events = run_chain(CodexCLI(events=[failure(USAGE_LIMIT)]), fallback)
        finally:
            plan_limits.ghi_het = real_record
        self.assertEqual((events[-1], fallback.ran), (DONE, 1))
        self.assertIn('CodexCLI:m', aux_engine._COOLDOWN, 'the refused link still rests')


if __name__ == '__main__':
    unittest.main()
