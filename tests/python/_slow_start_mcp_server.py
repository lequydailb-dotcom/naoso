"""Stand-in stdio MCP server that is slow to come up, the way `npx -y <package>` is on a cold cache.

Command line: `_slow_start_mcp_server.py --delay 2.0 --marker <dir> [--hang-list]`

Timeline of one run:
- touch `<marker>/started.<pid>` right away;
- sleep `--delay` seconds while ignoring stdin (as if npx were still downloading);
- touch `<marker>/ready.<pid>`, then answer newline-delimited JSON-RPC: `initialize`,
  `tools/list` (one tool, "echo") and `tools/call`.

`--hang-list` keeps answering `initialize` but never replies to `tools/list`, so the client sees
a server that is really stuck mid-request. The cold-install tests drive this file.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

ECHO_TOOL = {
    'name': 'echo',
    'description': 'Echo a text back',
    'inputSchema': {'type': 'object', 'properties': {'text': {'type': 'string'}}},
}
HANDSHAKE = {
    'protocolVersion': '2025-06-18',
    'capabilities': {'tools': {}},
    'serverInfo': {'name': 'slow-start', 'version': '1'},
}


def send(msg_id, **body):
    print(json.dumps({'jsonrpc': '2.0', 'id': msg_id, **body}), flush=True)


def touch(folder, stage):
    Path(folder, f'{stage}.{os.getpid()}').touch()


def answer(method, params, hang_list):
    """Result for one request, or None when the request should get no reply at all."""
    if method == 'initialize':
        return HANDSHAKE
    if method == 'tools/list':
        return None if hang_list else {'tools': [ECHO_TOOL]}
    if method == 'tools/call':
        text = ((params or {}).get('arguments') or {}).get('text', '')
        return {'content': [{'type': 'text', 'text': f'echo: {text}'}]}
    raise LookupError(method)


def incoming(stream):
    """Every well-formed JSON message on the stream; blank lines and garbage are dropped."""
    for raw in stream:
        text = raw.strip()
        if not text:
            continue
        try:
            yield json.loads(text)
        except ValueError:
            pass


def serve():
    cli = argparse.ArgumentParser()
    cli.add_argument('--delay', type=float, default=0.0)
    cli.add_argument('--marker', required=True)
    cli.add_argument('--hang-list', action='store_true')
    args = cli.parse_args()

    touch(args.marker, 'started')
    time.sleep(args.delay)
    touch(args.marker, 'ready')

    for request in incoming(sys.stdin):
        msg_id = request.get('id')
        if msg_id is None:
            # Notifications get no answer.
            continue
        try:
            result = answer(request.get('method'), request.get('params'), args.hang_list)
        except LookupError:
            send(msg_id, error={'code': -32601, 'message': 'no'})
        else:
            if result is not None:
                send(msg_id, result=result)


if __name__ == '__main__':
    serve()
