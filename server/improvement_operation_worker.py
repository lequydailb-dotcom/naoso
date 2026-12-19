"""A fresh process for one typed role; what the model writes never reaches production dispatch."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path as _Path

# Started as a script, so the server folder has to be importable before anything else loads.
_HERE = str(_Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

_PAYLOAD_KEYS = {'version', 'config_pin', 'workspace_root', 'receipt', 'capability_hash'}
_IDENTITY_KEYS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
_PACKET_LIMIT = 8 * 1024 * 1024
_BAD_PACKET = 'invalid_operation_worker_packet'


async def _verified_runtime(payload, manifest, pin, adapter_factory, native_session):
    """Check the engine the manifest version calls for; a native run gets its own channel."""
    if native_session is not None:
        if manifest['version'] != 2:
            raise ValueError('operation_native_input2_required')
        import improvement_native_worker as native_worker

        checked, _ = await native_worker.prepare_native_runtime(
            native_session, payload, kind='operation'
        )
        return checked, (native_session.receive, native_session.send)
    if manifest['version'] != 1:
        raise ValueError('operation_native_worker_required')
    import improvement_claude

    make_adapter = adapter_factory or improvement_claude.ClaudeTrialAdapter
    return make_adapter(pin).verify(), None


def _start_gate(identity, emit, read_control):
    """The hook run before each query: ask the host to start the engine and await its exact ack."""
    from improvement_store import _json

    expected = _json({'type': 'engine_start_ack', **identity})

    async def gate():
        await emit({'type': 'engine_start_requested', **identity})
        reply = await read_control()
        if type(reply) is not dict or _json(reply) != expected:
            raise ValueError('operation_engine_start_not_acknowledged')

    return gate


async def run_request(
    payload, read_control, emit, *, adapter_factory=None, engine_factory=None, native_session=None
):
    """Run one operation role from a validated payload and stream its events through `emit`."""
    import improvement_cases as cases
    import improvement_operation_profile as profiles
    import improvement_operation_workspace as workspaces
    import improvement_sandbox as sandbox
    from improvement_store import _hash as config_hash
    import improvement_worker as worker

    request = cases._frozen(payload)
    cases._fields(request, _PAYLOAD_KEYS)
    protocol = request['version']
    if type(protocol) is not int or protocol != 1:
        raise ValueError('unsupported_operation_worker_protocol')
    capability = request['capability_hash']
    cases._digest(capability)
    workspace_root = _Path(request['workspace_root'])
    barrier = sandbox.TrialWorkspace(workspace_root.parent / 'trials')
    workspace = workspaces.OperationWorkspace(workspace_root, brain_barrier=barrier)
    issued = request['receipt']
    manifest = workspace.validate(issued)
    pin = request['config_pin']
    if config_hash(pin) != manifest['engine_config_hash']:
        raise ValueError('operation_configuration_drift')
    verified, channel = await _verified_runtime(
        request, manifest, pin, adapter_factory, native_session
    )
    if channel is not None:
        read_control, emit = channel
    capable = verified.get('supported') and verified.get('capability_hash') == capability
    if not capable:
        raise ValueError('operation_capability_drift')
    identity = {name: issued[name] for name in _IDENTITY_KEYS}
    await emit({'type': 'worker_ready', **identity, 'capability_hash': capability})
    profile = profiles.OperationProfile(
        pin, workspace, issued, capability, before_query=_start_gate(identity, emit, read_control)
    )
    native = native_session is not None
    if native:
        profile.bind_native_runtime(
            native_session.runtime, environment=native_session._packet['environment']
        )
    make_engine = engine_factory
    if make_engine is None:
        import claude_cli

        make_engine = claude_cli.claude_engine
    run_tag = f'improvement-operation:{issued["operation_id"]}:{issued["attempt"]}'
    role_engine = make_engine(
        system_prompt=profile.system_prompt,
        cwd=issued['path'],
        tag=run_tag,
        allowed_tools=[],
        model=pin['model'],
    )
    role_engine.trial_profile = profile
    # A native run owns its process tree; only the SDK path needs its helpers hidden.
    shield = contextlib.nullcontext() if native else worker._sdk_hidden_processes()
    with shield:
        async for update in role_engine.query(profile.user_prompt()):
            await emit({'type': 'engine_event', **identity, 'event': update})
    if native:
        await native_session.runtime.aclose()
    await emit({'type': 'worker_complete', **identity, 'tool_denials': profile.denials})


def _read_line() -> bytes:
    """One newline-terminated line from stdin, within the packet limit."""
    line = sys.stdin.buffer.readline(_PACKET_LIMIT + 1)
    if not line or len(line) > _PACKET_LIMIT or not line.endswith(b'\n'):
        raise ValueError(_BAD_PACKET)
    return line


def _as_object(line: bytes) -> dict:
    decoded = json.loads(line)
    if type(decoded) is dict:
        return decoded
    raise ValueError(_BAD_PACKET)


def _is_native(payload: dict, version: int, kind: str) -> bool:
    return payload.get('version') == version or payload.get('type') == kind


def main():
    """Read the startup packet from stdin, run the role, and answer with JSON lines on stdout."""
    sink = sys.stdout.buffer
    counter = [0]
    via_native = False

    async def publish(event):
        counter[0] += 1
        packet = {'version': 1, 'sequence': counter[0], **event}
        text = json.dumps(packet, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        line = text.encode() + b'\n'
        if len(line) > _PACKET_LIMIT:
            raise ValueError('operation_worker_event_too_large')
        sink.write(line)
        sink.flush()

    async def next_control():
        return await asyncio.to_thread(lambda: _as_object(_read_line()))

    status = 0
    try:
        first = _read_line()
        startup = _as_object(first)
        if _is_native(startup, 3, 'startup3'):
            via_native = True
            raise ValueError('qualification_operation_forbidden')
        if _is_native(startup, 2, 'startup2'):
            via_native = True
            import improvement_native_worker as native_worker

            with contextlib.redirect_stdout(sys.stderr):
                return asyncio.run(native_worker.run_startup2(first, entrypoint='operation'))
        with contextlib.redirect_stdout(sys.stderr):
            asyncio.run(run_request(startup, next_control, publish))
    except Exception as failure:
        status = 1
        # A native route reports through its own channel; only the plain protocol gets this line.
        if not via_native:
            notice = {
                'type': 'worker_error',
                'reason': 'operation_worker_failed',
                'error_type': type(failure).__name__,
            }
            asyncio.run(publish(notice))
    return status


if __name__ == '__main__':
    sys.exit(main())
