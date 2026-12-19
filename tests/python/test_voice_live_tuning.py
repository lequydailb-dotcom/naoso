"""Gemini Live can ignore speech aimed elsewhere, and reply timing comes in three presets.

Run it alone or through tests/run.py. Offline. Proactive audio (the fix for a TV talking in the room) and the turn presets are preview
fields. If a server rejects them the call must survive, so the provider reconnects once without
them. The "normal" preset has to send exactly the payload sent before these options existed.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import unittest

import voice_live

GEMINI_KEY_SETTINGS = {'gemini_api_key': 'x'}


def gemini(**options):
    return voice_live.GeminiLive('k', model='gemini-3.1-flash-live-preview', **options)


def setup_of(provider):
    return provider.setup_message()['setup']


def activity_detection(turn):
    return setup_of(gemini(turn=turn))['realtimeInputConfig']['automaticActivityDetection']


def openai_silence_ms(turn):
    message = voice_live.OpenAIRealtime('k', turn=turn).setup_message()
    return message['session']['audio']['input']['turn_detection']['silence_duration_ms']


def replace_connect_once(provider, attempt):
    """Swap the single-connection step so connect() can run without a socket."""
    provider._connect_once = attempt


class SetupPayloadTests(unittest.TestCase):
    def test_untouched_options_send_the_legacy_setup(self):
        provider = gemini()
        setup = setup_of(provider)
        self.assertNotIn('proactivity', setup)
        self.assertNotIn('realtimeInputConfig', setup)
        self.assertIn('.v1beta.', provider.url())

    def test_proactive_audio_switches_to_the_alpha_endpoint(self):
        provider = gemini(proactive=True)
        self.assertEqual(setup_of(provider)['proactivity'], {'proactiveAudio': True})
        self.assertIn('.v1alpha.', provider.url())

    def test_fast_and_slow_presets_tune_activity_detection(self):
        fast = activity_detection('fast')
        slow = activity_detection('slow')
        self.assertLess(fast['silenceDurationMs'], slow['silenceDurationMs'])
        self.assertEqual(fast['endOfSpeechSensitivity'], 'END_SENSITIVITY_HIGH')
        self.assertEqual(slow['endOfSpeechSensitivity'], 'END_SENSITIVITY_LOW')
        self.assertNotIn('realtimeInputConfig', setup_of(gemini(turn='normal')))
        # Unknown values fall back to the safe default.
        self.assertEqual(voice_live.turn_preset('weird'), 'normal')

    def test_openai_normal_preset_stays_at_500ms(self):
        self.assertEqual(openai_silence_ms('normal'), 500)
        self.assertLess(openai_silence_ms('fast'), 500)
        self.assertGreater(openai_silence_ms('slow'), 500)

    def test_settings_pick_provider_options_with_proactive_on_by_default(self):
        defaults = voice_live.make_provider(
            {'voice': {'live_provider': 'gemini'}, 'model': GEMINI_KEY_SETTINGS}
        )
        self.assertTrue(defaults.proactive)
        self.assertEqual(defaults.turn, 'normal')

        tuned_voice = {'live_provider': 'gemini', 'live_proactive': False, 'live_turn': 'slow'}
        tuned = voice_live.make_provider({'voice': tuned_voice, 'model': GEMINI_KEY_SETTINGS})
        self.assertFalse(tuned.proactive)
        self.assertEqual(tuned.turn, 'slow')

        gpt = voice_live.make_provider(
            {'voice': {'live_provider': 'gpt-live'}, 'model': {'openai_api_key': 'x'}}
        )
        self.assertIsInstance(gpt, voice_live.GPTLive)


class FallbackAfterRejectedSetupTests(unittest.TestCase):
    def test_rejected_preview_fields_trigger_one_plain_retry(self):
        provider = gemini(proactive=True, turn='fast')
        attempts = []

        async def reject_first_attempt():
            attempts.append((provider.url(), dict(setup_of(provider))))
            if len(attempts) == 1:
                raise RuntimeError('Gemini Live rejected session setup.')

        replace_connect_once(provider, reject_first_attempt)
        asyncio.run(provider.connect())
        self.assertEqual(len(attempts), 2)
        (_, first_setup), (retry_url, retry_setup) = attempts
        self.assertIn('proactivity', first_setup)
        self.assertNotIn('proactivity', retry_setup)
        self.assertNotIn('realtimeInputConfig', retry_setup)
        self.assertIn('.v1beta.', retry_url)
        self.assertFalse(
            provider.optional_fields, 'remains off for the whole call, later reconnects too'
        )

    def test_failure_without_preview_fields_raises_at_once(self):
        provider = gemini()
        attempt_count = []

        async def always_fail():
            attempt_count.append(1)
            raise RuntimeError('bad key')

        replace_connect_once(provider, always_fail)
        with self.assertRaises(RuntimeError):
            asyncio.run(provider.connect())
        self.assertEqual(len(attempt_count), 1)


if __name__ == '__main__':
    unittest.main()
