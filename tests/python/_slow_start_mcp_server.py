"""Fake stdio MCP server that takes a while to become ready, like `npx -y <package>` on a cold cache.

    python _slow_start_mcp_server.py --delay 2.0 --marker <dir> [--hang-list]

On start it creates `<marker>/started.<pid>`, then sleeps for `--delay` seconds without reading
stdin (npx is still downloading, nobody answers), creates `<marker>/ready.<pid>` and starts
serving NDJSON JSON-RPC: initialize, tools/list (a single tool called "echo") and tools/call.
With --hang-list it answers initialize but never tools/list, which looks like a server that is
truly stuck in the middle of a request. Used by the cold-install tests."""

import argparse
import json
import os
import sys
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--delay', type=float, default=0.0)
    parser.add_argument('--marker', required=True)
    parser.add_argument('--hang-list', action='store_true')
    opts = parser.parse_args()
    my_pid = os.getpid()
    open(os.path.join(opts.marker, f'started.{my_pid}'), 'w').close()
    time.sleep(opts.delay)
    open(os.path.join(opts.marker, f'ready.{my_pid}'), 'w').close()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            request = json.loads(raw)
        except ValueError:
            continue
        verb, req_id = request.get('method'), request.get('id')
        if req_id is None:
            continue
        if verb == 'initialize':
            payload = {
                'protocolVersion': '2025-06-18',
                'capabilities': {'tools': {}},
                'serverInfo': {'name': 'slow-start', 'version': '1'},
            }
        elif verb == 'tools/list':
            if opts.hang_list:
                continue
            payload = {
                'tools': [
                    {
                        'name': 'echo',
                        'description': 'Echo a text back',
                        'inputSchema': {
                            'type': 'object',
                            'properties': {'text': {'type': 'string'}},
                        },
                    }
                ]
            }
        elif verb == 'tools/call':
            echoed = ((request.get('params') or {}).get('arguments') or {}).get('text', '')
            payload = {'content': [{'type': 'text', 'text': f'echo: {echoed}'}]}
        else:
            print(
                json.dumps(
                    {'jsonrpc': '2.0', 'id': req_id, 'error': {'code': -32601, 'message': 'no'}}
                ),
                flush=True,
            )
            continue
        print(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': payload}), flush=True)


if __name__ == '__main__':
    main()
