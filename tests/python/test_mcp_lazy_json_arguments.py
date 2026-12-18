"""Tool arguments sent as JSON text must reach the guarded handler unchanged."""

import _paths  # noqa: F401
import asyncio
import json
import os
import tempfile
import unittest

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='lazy-json-test-'))
import mcp_hub


class JsonArgumentRoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.seen = []

        async def recording_handler(arguments):
            self.seen.append(arguments)
            return json.dumps(arguments)

        catalog_entry = {
            'fn': 'synthetic_tool',
            'name': 'synthetic_tool',
            'description': 'Synthetic only',
            'schema': {'type': 'object', 'properties': {'op': {'type': 'string'}}},
        }
        granted = {'synthetic_tool': {'call': recording_handler}}
        _, self.routes = mcp_hub._lazy_tools_and_route([], {}, [catalog_entry], granted, 8)

    def _run_tool(self, tool_name='synthetic_tool', **extra):
        runner = self.routes['naota_run_tool']['call']
        return asyncio.run(runner({'name': tool_name, **extra}))

    def test_encoded_nested_columns_touch_guard_same(self) -> None:
        payload = {'op': 'ingest', 'event': {'sender_id': '123', 'ocr': {'bill_amount': 600000}}}
        self._run_tool(args_json=json.dumps(payload))
        self.assertEqual(self.seen, [payload])

    def test_prior_argument_shapes_remain_supported(self) -> None:
        self._run_tool(args={'op': 'pending'})
        self._run_tool(args='{"op":"pending"}')
        self.assertEqual(self.seen, [{'op': 'pending'}, {'op': 'pending'}])

    def test_invalid_and_conflicting_arguments_never_dispatch(self) -> None:
        bad_inputs = [
            {'args_json': '{'},
            {'args_json': '[]'},
            {'args_json': 1},
            {'args': {'op': 'get'}, 'args_json': '{"op":"pending"}'},
        ]
        for extra in bad_inputs:
            self.assertTrue(self._run_tool(**extra).startswith('ERROR:'))
        self.assertEqual(self.seen, [])

    def test_ungranted_utility_is_still_blocked(self) -> None:
        reply = self._run_tool('not_granted', args_json='{"op":"pending"}')
        self.assertTrue(reply.startswith('ERROR:'))
        self.assertEqual(self.seen, [])


if __name__ == '__main__':
    unittest.main()
