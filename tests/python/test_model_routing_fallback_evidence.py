"""Which model really ran: the fallback chain and Kanban jobs keep evidence of it."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import _paths  # noqa: E402,F401  (puts server/ on sys.path)

SCRATCH = Path(tempfile.mkdtemp(prefix='naota_model_evidence_test_'))
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH / 'state')
os.environ['BRAINS_DIR'] = str(SCRATCH / 'brains')

import pytest  # noqa: E402
import aux_engine  # noqa: E402
from tasks import TasksDeps, TasksFeature  # noqa: E402

CONFIGURED = {'provider': 'anthropic-cli', 'model': 'claude-sonnet-4-6'}
PRIMARY = ('anthropic-cli', 'claude-sonnet-4-6')
FALLBACK_KEYS = ('fallback_from', 'fallback_reason')


def fails(message):
    return [{'type': 'error', 'content': message}]


def acts_then_fails(tool, message):
    return [{'type': 'tool_call', 'name': tool}, {'type': 'error', 'content': message}]


class ScriptedEngine:
    """An engine that replays a fixed list of events and counts how often it was asked."""

    def __init__(
        self, provider: str, model: str, *, available: bool = True, events=None, tag: str = ''
    ):
        self.provider = provider
        self.model = model
        self.tag = tag
        self.calls = 0
        self._up = available
        self._script = list(events) if events else [{'type': 'final', 'content': 'done'}]

    def is_available(self) -> bool:
        return self._up

    def reset_session(self):
        return None

    async def query(self, _prompt: str):
        self.calls += 1
        for event in self._script:
            yield event


def primary_engine(**options):
    return ScriptedEngine(*PRIMARY, **options)


def drain(chain):
    async def collect():
        return [event async for event in chain.query('hello')]

    return asyncio.run(collect())


def reached_final(events):
    return any(event.get('type') == 'final' for event in events)


def evidence(engine):
    return aux_engine.execution_info(engine, configured=CONFIGURED)


def who(info):
    return info['provider'], info['model'], info['fallback_from']


def tasks_feature(tmp_path: Path) -> tuple[Path, TasksFeature]:
    brain = tmp_path / 'BrainModel'
    brain.mkdir(exist_ok=True)

    def write_text(path, text):
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')

    deps = TasksDeps(
        brain_root=lambda _value: str(brain),
        atomic_write_text=write_text,
        execute_workflow=lambda *_args, **_kwargs: iter(()),
        workflows_dir=lambda root: Path(root) / 'workflows',
        build_system_prompt=lambda _brain: 'sys',
        aux_model=lambda: None,
        safe_tools=[],
        state_dir=tmp_path / 'state',
    )
    return brain, TasksFeature(deps)


def test_the_chain_reports_what_ran_and_why_it_fell_back():
    """_FallbackChain plus execution_info name the provider/model that ran and the fallback reason."""
    cooldown = aux_engine._COOLDOWN
    cooldown.clear()
    try:
        # A healthy primary runs alone.
        first, spare = primary_engine(), ScriptedEngine('openrouter', 'openai/gpt-4o-mini')
        chain = aux_engine._FallbackChain([first, spare])
        assert reached_final(drain(chain)) and (first.calls, spare.calls) == (1, 0)
        assert evidence(chain) == dict(zip(('provider', 'model'), PRIMARY, strict=True))

        # The primary fails before any tool call: the second engine runs and the switch is recorded.
        cooldown.clear()
        first = primary_engine(events=fails('rate limit 429'))
        spare = ScriptedEngine('openai', 'gpt-5-mini')
        chain = aux_engine._FallbackChain([first, spare])
        assert reached_final(drain(chain)) and (first.calls, spare.calls) == (1, 1)
        info = evidence(chain)
        assert who(info) == ('openai', 'gpt-5-mini', 'anthropic-cli')
        assert '429' in info['fallback_reason']

        # The primary is now cooling down: the second engine runs straight away, citing the cooldown.
        first, spare = primary_engine(), ScriptedEngine('openai', 'gpt-5-mini')
        chain = aux_engine._FallbackChain([first, spare])
        assert reached_final(drain(chain)) and (first.calls, spare.calls) == (0, 1)
        info = evidence(chain)
        assert (info['provider'], info['fallback_from']) == ('openai', 'anthropic-cli')
        assert 'cooldown' in info['fallback_reason'].lower()

        # Still cooling, the second engine fails and the primary recovers: no fallback onto itself.
        first = primary_engine()
        spare = ScriptedEngine('openai', 'gpt-5-mini', events=fails('rate limit 429'))
        chain = aux_engine._FallbackChain([first, spare])
        assert reached_final(drain(chain)) and (first.calls, spare.calls) == (1, 1)
        assert evidence(chain) == {'provider': PRIMARY[0], 'model': PRIMARY[1]}

        # The primary fails AFTER a tool call: the chain stops, the second engine never runs.
        cooldown.clear()
        first = primary_engine(events=acts_then_fails('send', 'network reset'))
        spare = ScriptedEngine('openai', 'gpt-5-mini')
        chain = aux_engine._FallbackChain([first, spare])
        assert drain(chain)[-1]['type'] == 'error' and (first.calls, spare.calls) == (1, 0)
        assert 'network reset' in chain.last_run().get('error', '')

        # An unavailable primary hands over; a lone engine that differs from the setting also says so.
        cooldown.clear()
        first = primary_engine(available=False)
        spare = ScriptedEngine('gemini', 'gemini-2.5-flash')
        chain = aux_engine._FallbackChain([first, spare])
        assert reached_final(drain(chain))
        info = evidence(chain)
        assert who(info) == ('gemini', 'gemini-2.5-flash', 'anthropic-cli')
        assert info['fallback_reason']
        lone = evidence(ScriptedEngine('openrouter', 'openai/gpt-4o-mini'))
        assert (lone['provider'], lone['fallback_from']) == ('openrouter', 'anthropic-cli')
        assert lone['fallback_reason']

        # An unavailable primary and a failing second engine: every engine failed.
        cooldown.clear()
        first = primary_engine(available=False)
        spare = ScriptedEngine('openai', 'gpt-5-mini', events=fails('bad gateway 502'))
        chain = aux_engine._FallbackChain([first, spare])
        assert drain(chain)[-1]['type'] == 'error' and (first.calls, spare.calls) == (0, 1)
        info = evidence(chain)
        assert who(info) == ('openai', 'gpt-5-mini', 'anthropic-cli')
        assert info['fallback_reason'] and '502' in chain.last_run().get('error', '')

        # The second engine acted and then failed: the early return still keeps the evidence.
        cooldown.clear()
        first = primary_engine(available=False)
        spare = ScriptedEngine(
            'gemini', 'gemini-2.5-flash', events=acts_then_fails('read', 'tool timeout')
        )
        chain = aux_engine._FallbackChain([first, spare])
        assert drain(chain)[-1]['type'] == 'error' and (first.calls, spare.calls) == (0, 1)
        info = evidence(chain)
        assert who(info) == ('gemini', 'gemini-2.5-flash', 'anthropic-cli')
        assert info['fallback_reason'] and 'tool timeout' in chain.last_run().get('error', '')
    finally:
        cooldown.clear()


def test_a_kanban_job_and_its_card_show_the_fallback(tmp_path: Path):
    """Kanban _execute and _card expose provider, model, fallback_from and fallback_reason."""
    aux_engine._COOLDOWN.clear()
    brain, feature = tasks_feature(tmp_path)
    try:
        task_id = feature.store.enqueue(
            str(brain), 'Model audit', 'Run check', capability='files', status='ready'
        )
        task = feature.store.get_task(task_id)
        chain = aux_engine._FallbackChain(
            [
                primary_engine(events=fails('plan quota exhausted')),
                ScriptedEngine(
                    'openrouter',
                    'openai/gpt-4o-mini',
                    events=[{'type': 'final', 'content': 'Verified result'}],
                ),
            ]
        )

        def make_claude(**kwargs):
            return primary_engine(tag=kwargs.get('tag', ''))

        with (
            patch.object(aux_engine, 'read_spec', return_value=dict(CONFIGURED)),
            patch.object(aux_engine, 'apply', return_value=chain),
            patch('tasks.claude_engine', side_effect=make_claude),
        ):
            result, error, _asked, meta = asyncio.run(feature._execute(task))

        assert not error and 'Verified result' in result
        assert who(meta) == ('openrouter', 'openai/gpt-4o-mini', 'anthropic-cli')
        assert 'quota' in meta['fallback_reason'].lower()
        card_meta = TasksFeature._card({**task, 'metadata': meta})['metadata']
        missing = [key for key in ('provider', 'model', *FALLBACK_KEYS) if key not in card_meta]
        assert not missing, missing
    finally:
        aux_engine._COOLDOWN.clear()
        feature.store.close()


def test_the_worker_keeps_run_metadata_and_drops_a_stale_fallback(tmp_path: Path):
    """_run_worker stores provider/model on error and needs_input, and a clean retry drops old fallback keys."""
    brain, feature = tasks_feature(tmp_path)
    try:
        stale = {
            'provider': 'openrouter',
            'model': 'openai/gpt-4o-mini',
            'fallback_from': 'anthropic-cli',
            'fallback_reason': 'rate limit 429',
        }
        task_id = feature.store.enqueue(
            str(brain),
            'Retry model audit',
            'Run check',
            capability='files',
            status='ready',
            metadata=stale,
        )

        async def run_once(
            worker: str, res: str = '', err: str = '', ask: bool = False, **run_meta
        ) -> dict:
            meta = {
                'route': 'auto',
                'capability': 'files',
                'execution_mode': 'auto',
                'tool_calls': ['Read'],
                **run_meta,
            }

            async def scripted_execute(_task):
                return res, err, ask, meta

            feature._execute = scripted_execute
            await feature._run_worker(feature.store.claim(task_id, worker), worker)
            return feature.store.get_task(task_id)

        def on_primary(meta):
            return (meta['provider'], meta['model']) == PRIMARY

        def no_fallback(meta):
            return not any(key in meta for key in FALLBACK_KEYS)

        async def scenario():
            # A passing error on the primary drops the stale fallback keys.
            after_error = await run_once(
                'w1', err='connection reset', provider=PRIMARY[0], model=PRIMARY[1]
            )
            assert after_error['status'] == 'ready'
            assert on_primary(after_error['metadata'])
            assert no_fallback(after_error['metadata'])

            # needs_input after a fallback records the current provider, model and fallback.
            asking = await run_once(
                'w2',
                res='[[NEEDS_INPUT]] Target branch?',
                ask=True,
                provider='openai',
                model='gpt-5-mini',
                fallback_from='anthropic-cli',
                fallback_reason='rate limit 429',
            )
            assert (asking['status'], asking['block_kind']) == ('blocked', 'needs_input')
            assert who(asking['metadata']) == ('openai', 'gpt-5-mini', 'anthropic-cli')

            # A clean needs_input retry on the primary drops the stale fallback keys.
            feature.store.answer(task_id, 'main')
            asking_again = await run_once(
                'w3',
                res='[[NEEDS_INPUT]] Confirm deploy?',
                ask=True,
                provider=PRIMARY[0],
                model=PRIMARY[1],
            )
            assert on_primary(asking_again['metadata'])
            assert no_fallback(asking_again['metadata'])

            # A clean finish on the primary keeps qa and still has no fallback keys.
            feature.store.answer(task_id, 'yes')
            finished = await run_once(
                'w4', res='Verified clean primary run', provider=PRIMARY[0], model=PRIMARY[1]
            )
            assert finished['status'] == 'done' and finished['metadata'].get('qa')
            assert on_primary(finished['metadata'])
            assert no_fallback(finished['metadata'])
            card_meta = TasksFeature._card(finished)['metadata']
            assert on_primary(card_meta)
            assert no_fallback(card_meta)

        asyncio.run(scenario())
    finally:
        feature.store.close()


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
