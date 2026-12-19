"""naota_run_tool must forward dynamic arguments intact and still go through the guarded call.

The lazy tool router accepts three argument shapes (a dict, a JSON string in `args`, and a JSON
string in `args_json`). Whatever the shape, the payload has to arrive at the granted tool
unchanged, broken or ambiguous input must be refused before dispatch, and a tool that was never
granted stays out of reach.
"""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import os
import tempfile
import unittest

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='lazy-json-test-'))
import mcp_hub

FAKE_TOOL_NAME = 'synthetic_tool'


def _fake_tool_spec():
    return {
        'name': FAKE_TOOL_NAME,
        'fn': FAKE_TOOL_NAME,
        'description': 'Synthetic only',
        'schema': {'type': 'object', 'properties': {'op': {'type': 'string'}}},
    }


class RunToolArgumentForwarding(unittest.TestCase):
    def setUp(self):
        self.received = []

        async def recording_guard(arguments):
            self.received.append(arguments)
            return json.dumps(arguments)

        granted = {FAKE_TOOL_NAME: {'call': recording_guard}}
        _, self.route = mcp_hub._lazy_tools_and_route([], {}, [_fake_tool_spec()], granted, 8)

    def _run_tool(self, request):
        runner = self.route['naota_run_tool']['call']
        return asyncio.run(runner(request))

    def _invoke_fake(self, **fields):
        return self._run_tool({'name': FAKE_TOOL_NAME, **fields})

    def test_json_string_with_nested_objects_is_forwarded_as_is(self):
        nested = {'op': 'ingest', 'event': {'sender_id': '123', 'ocr': {'bill_amount': 600000}}}
        self._invoke_fake(args_json=json.dumps(nested))
        self.assertEqual(self.received, [nested])

    def test_dict_and_json_string_in_args_still_work(self):
        self._invoke_fake(args={'op': 'pending'})
        self._invoke_fake(args='{"op":"pending"}')
        self.assertEqual(self.received, [{'op': 'pending'}, {'op': 'pending'}])

    def test_bad_or_double_arguments_are_refused_before_dispatch(self):
        rejected_requests = [
            {'args_json': '{'},
            {'args_json': '[]'},
            {'args_json': 1},
            {'args': {'op': 'get'}, 'args_json': '{"op":"pending"}'},
        ]
        for request in rejected_requests:
            self.assertTrue(self._invoke_fake(**request).startswith('ERROR:'))
        self.assertEqual(self.received, [])

    def test_tool_outside_the_grant_is_refused(self):
        reply = self._run_tool({'name': 'not_granted', 'args_json': '{"op":"pending"}'})
        self.assertTrue(reply.startswith('ERROR:'))
        self.assertEqual(self.received, [])


if __name__ == '__main__':
    unittest.main()
