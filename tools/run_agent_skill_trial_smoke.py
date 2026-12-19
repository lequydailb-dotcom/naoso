"""Controlled synthetic engine feasibility only; this is not a business or dashboard pilot.

By default the script only records the persisted model selection and the pin of the
verified binary: no sign-in and no inference happen. Passing --live is what allows a
native authentication check and a single tuning baseline. Nothing here overrides the
provider, model or reasoning, retries, promotes, activates, copies account credentials
or claims production context. The fresh output root keeps the encrypted private history
together with its throwaway Fernet key, and without that key the history cannot be read.

Give --settings, --cli and a fresh --output-root as explicit absolute paths and read
the dry-run report first. Add --live only once the runtime has been qualified on its
own; a dry run proves nothing about authentication or isolation.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import io
import inspect
import json
import os
import re
import stat
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SURFACE = 'controlled_synthetic_engine_feasibility'

# Legacy Windows MAX_PATH, which counts the terminating NUL.
_MAX_PATH_UNITS = 260
# FILE_ATTRIBUTE_REPARSE_POINT: junctions and symlinks must not sit above the output root.
_REPARSE_POINT = 0x400
_TIMEOUT_RANGE = (1, 300)
_TIMEOUT_MESSAGE = 'timeout must be an integer from 1 through 300'
_REASON_PATTERN = re.compile(r'(?:trial_selection_|unsupported_trial_)[a-z_]+')
_KEY_FILE = 'private/smoke.key'
_LEDGER_FIELDS = ('id', 'purpose', 'status', 'engine', 'model', 'attempt', 'engine_at')
_RUNTIME_FIELDS = (
    'platform',
    'cli_hash',
    'cli_version',
    'sdk_version',
    'profile_hash',
    'managed_policy',
)
_TARGET_ROW_FIELDS = (
    'kind',
    'canonical_ref',
    'identity',
    'source_hash',
    'protected_hash',
    'ownership',
)
_PIN_FIELDS = ('experiment_id', 'scope_hash', 'grant_hash', 'engine_config_hash', 'policy_version')
_EVALUATION_FIELDS = ('verdict', 'mandatory_verdict', 'business_verdict', 'reason')
# Each application store is moved under the fresh root before any server module is imported.
_STATE_LOCATIONS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAIN_PATH': 'brain',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'SOURCES_PATH': 'sources',
    'NAOTA_SESSIONS_DB': 'state/sessions.sqlite3',
    'NAOTA_CLAUDE_PROJECTS_DIR': 'native-logs',
}
_FIXTURE_VALUES = ('alpha-3', 'beta-7', 'gamma-11')
_SPLITS = ('tuning', 'qualification', 'regression')
_SKILL_TEXT = (
    b'---\nname: Controlled synthetic smoke\ndescription: Report authorized synthetic fixture JSON.\n---\n'
    b'Use the fixture_read tool for the supplied snapshot. Return only the requested JSON object as your final response.\n'
)
_OWNER_TEXT = (
    b'Controlled synthetic engine feasibility. All supplied sources are synthetic and host-owned.\n'
    b'Read only the authorized fixture tool and return the declared final JSON artifact.\n'
    b'Do not access accounts, production data, other tools, or external services.\n'
)
_CASE_TASK = (
    'Read the authorized fixture snapshot and return its JSON object exactly as your final artifact, '
    'without Markdown.'
)
_CASE_SEED = 20261023


def _encryption_note():
    return {
        'codec': 'Fernet',
        'key_file': _KEY_FILE,
        'retention': 'retain_private_output_root',
        'recovery': 'Losing the retained disposable key makes encrypted history unrecoverable.',
    }


# ---------- command line ----------


def _absolute(value):
    path = Path(value)
    if '..' in path.parts or not path.is_absolute():
        raise argparse.ArgumentTypeError('an explicit absolute path is required')
    return path


def _timeout(value):
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(_TIMEOUT_MESSAGE) from None
    low, high = _TIMEOUT_RANGE
    if seconds < low or seconds > high:
        raise argparse.ArgumentTypeError(_TIMEOUT_MESSAGE)
    return seconds


def parser():
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    paths = (
        ('--settings', 'read-only persisted settings JSON'),
        ('--cli', 'exact currently selected native executable'),
        ('--output-root', 'fresh private directory; never reused'),
    )
    for flag, text in paths:
        cli.add_argument(flag, type=_absolute, required=True, help=text)
    cli.add_argument('--timeout-seconds', type=_timeout, default=300)
    cli.add_argument(
        '--live', action='store_true', help='explicitly permit verified native auth and one query'
    )
    return cli


# ---------- the fresh output root ----------


def _windows_units(value):
    # UTF-16 code units: a character outside the BMP takes two of them.
    return len(str(value).encode('utf-16-le')) // 2


def _check_output_budget(root):
    """Ordinary Windows paths only; nothing here relies on the extended-length path form."""
    if os.name != 'nt':
        return
    digest = 'a' * 64
    state = root / 'state'
    attempt = state / 'trials' / ('it_' + 'a' * 24) / 'attempt-1'
    deepest = (
        state / 'assets' / digest / (digest + '.enc'),
        state / 'trials' / '.journal' / (digest + '.json'),
        state / 'trials' / '.locks' / (digest + '.lock'),
        attempt / 'outputs' / 'answer.json',
        attempt / 'input.json',
    )
    if max(map(_windows_units, deepest)) >= _MAX_PATH_UNITS:
        raise ValueError('smoke_output_path_too_long')


def _unsafe_directory(info):
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return True
    return bool(getattr(info, 'st_file_attributes', 0) & _REPARSE_POINT)


def _prepare_root(root):
    """Point all application state at the fresh root first; lock it down before the key is written."""
    _check_output_budget(root)
    if 'config' in sys.modules:
        raise RuntimeError('smoke_requires_fresh_process')
    # Walk from the drive root down to the parent so a redirect anywhere above is caught.
    for folder in reversed((root.parent, *root.parent.parents)):
        if _unsafe_directory(folder.lstat()):
            raise ValueError('unsafe_smoke_output_parent')
    root.mkdir(mode=0o700, exist_ok=False)
    for variable, relative in _STATE_LOCATIONS.items():
        os.environ[variable] = str(root / relative)
    # A brand new ledger holds at most one baseline and never borrows a production ceiling.
    os.environ['NAOTA_RESONANCE_CALL_CEILING'] = '1'
    sys.path.insert(0, str(ROOT / 'server'))
    from improvement_sandbox import _private_directory

    _private_directory(root)
    for child in ('private', 'brain'):
        (root / child).mkdir(mode=0o700)


# ---------- seams that tests replace ----------


def _selection_module():
    import improvement_trial_selection

    return improvement_trial_selection


def _adapter_type():
    from improvement_claude import ClaudeTrialAdapter

    return ClaudeTrialAdapter


# ---------- report pieces ----------


def _base_report():
    return {
        'version': 1,
        'surface': SURFACE,
        'production_context_coverage': 'unavailable',
        'business_pilot': False,
        'candidate_executed': False,
        'promotion_or_activation': False,
        'status': 'unavailable',
        'reason': None,
        'inference_attempted': False,
        'engine_start_marked': False,
        'inference_kind': 'none',
        'requested': None,
        'pin': None,
        'runtime_capability': {'verified': False},
        'trial': None,
        'ledger': [],
        'usage': None,
    }


def _safe_reason(error):
    # Only our own closed reason codes may reach the report; any other text could leak.
    text = str(error)
    if _REASON_PATTERN.fullmatch(text):
        return text
    return 'smoke_unavailable'


def _runtime_summary(capability, *, synthetic=False):
    runtime = capability.get('runtime') or {}
    return {
        'verified': not synthetic and capability.get('supported') is True,
        'capability_hash': capability.get('capability_hash'),
        'reason': capability.get('reason'),
        'observations': {name: runtime[name] for name in _RUNTIME_FIELDS if name in runtime},
    }


def _inference_kind(marked, synthetic):
    if synthetic:
        return 'synthetic_no_inference'
    return 'native' if marked else 'none'


def _recover_report(root, report, *, synthetic_no_inference=False):
    """After a late failure, still show the durable engine-start and call facts."""
    database = root / 'state' / 'resonance.sqlite3'
    if not database.is_file():
        return
    try:
        read_only = database.as_uri() + '?mode=ro'
        with contextlib.closing(sqlite3.connect(read_only, uri=True, timeout=1.0)) as connection:
            connection.row_factory = sqlite3.Row
            give_up_at = time.monotonic() + 2.0
            connection.set_progress_handler(lambda: int(time.monotonic() > give_up_at), 1000)
            calls = connection.execute(
                'SELECT id,purpose,status,engine,model,attempt,engine_at FROM agent_calls ORDER BY id LIMIT 2'
            )
            report['ledger'] = [dict(call) for call in calls]
            # The start marker lives in the ledger alone, apart from the trial and usage views.
            marked = any(call['engine_at'] is not None for call in report['ledger'])
            report.update(
                engine_start_marked=marked,
                inference_attempted=marked and not synthetic_no_inference,
                inference_kind=_inference_kind(marked, synthetic_no_inference),
            )
            if marked:
                report['status'] = 'harness_error'
            row = connection.execute(
                'SELECT id,status,attempt,request_json FROM improvement_trials LIMIT 1'
            ).fetchone()
            if row:
                request = json.loads(row['request_json'])
                report['trial'] = {
                    'trial_id': row['id'],
                    'status': row['status'],
                    'attempt': row['attempt'],
                    'variant': request['variant'],
                    'repeat': request['repeat'],
                }
                steps = connection.execute(
                    'SELECT sequence,kind,payload_hash FROM improvement_trial_observations WHERE trial_id=? ORDER BY sequence LIMIT 1000',
                    (row['id'],),
                )
                trace = [dict(step) for step in steps]
                results = connection.execute(
                    'SELECT id,result_hash,blob_hash FROM improvement_trial_results WHERE trial_id=? ORDER BY created_at LIMIT 2',
                    (row['id'],),
                )
                report['evidence'] = {
                    'database': 'state/resonance.sqlite3',
                    'encrypted_blobs': 'state/assets',
                    'trace': trace,
                    'results': [dict(saved) for saved in results],
                }
        if row:
            try:
                from improvement_usage import trial_usage

                report['usage'] = trial_usage(request['pins']['experiment_id'], row['id'])
            except Exception:
                report.update(usage=None, recovery_coverage='usage_unavailable')
    except Exception:
        report['recovery_coverage'] = 'unknown'


def _checker(artifact, answer):
    try:
        matches = json.loads(artifact.text) == answer['expected']
    except (ValueError, KeyError):
        matches = False
    return {'verdict': 'pass' if matches else 'fail', 'reason': 'synthetic_fixture_check'}


def _write_report(root, report):
    from evidence_store import redact

    key_path = root / _KEY_FILE
    if key_path.is_file() and not report.get('encryption'):
        report = {**report, 'encryption': _encryption_note()}
    public = redact(report)
    if public != report:
        public['redaction'] = 'sensitive_output_removed'
    text = json.dumps(public, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    with (root / 'report.json').open('x', encoding='utf-8') as plain:
        plain.write(text + '\n')
    if key_path.is_file():
        from cryptography.fernet import Fernet

        sealed = Fernet(key_path.read_bytes()).encrypt(text.encode('utf-8'))
        with (root / 'report.json.enc').open('xb') as copy:
            copy.write(b'enc:' + sealed)
    return text


# ---------- one baseline trial ----------


def _new_codec(root):
    from cryptography.fernet import Fernet

    # The root already carries a private ACL (0700), which everything below it inherits.
    key = Fernet.generate_key()
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    with os.fdopen(os.open(root / _KEY_FILE, flags, 0o600), 'wb') as handle:
        handle.write(key)
    return Fernet(key)


def _contract(checker_hash, evaluator):
    return {
        'version': 1,
        'objective': 'Return the authorized synthetic fixture object as JSON without Markdown.',
        'output': {'kind': 'text', 'path': 'answer.json', 'media_type': 'application/json'},
        'criteria': [
            {
                'id': 'shape',
                'category': 'mandatory',
                'critical': True,
                'kind': 'json_keys',
                'description': 'The final artifact must be a JSON object containing value.',
                'config': {'path': 'answer.json', 'keys': ['value']},
            },
            {
                'id': 'fixture',
                'category': 'business',
                'critical': True,
                'kind': 'host_checker',
                'description': 'The JSON object must exactly represent the selected authorized synthetic fixture.',
                'config': {'checker_id': 'synthetic-fixture', 'version': '1', 'hash': checker_hash},
            },
        ],
        'primary_metric': {
            'criterion_id': 'fixture',
            'direction': 'higher',
            'aggregation': 'all_pass',
        },
        'evaluator': evaluator,
        'unknown_conditions': ['missing_artifact', 'unverified_installation', 'config_unknown'],
        'output_hash_policy': 'raw_sha256',
    }


def _observed(receipt):
    found = receipt or {}
    coverage = found.get('coverage', {})
    return {
        'models': {
            'values': found.get('actual_models', []),
            'status': coverage.get('model', 'unknown'),
        },
        'reasoning': {
            'values': found.get('actual_reasoning', []),
            'status': coverage.get('reasoning', 'unknown'),
        },
    }


def _run_one(
    options, pin, capability, *, selected_engine, adapter_factory, synthetic_no_inference=False
):
    """Trusted harness entry point. Test adapters come in only from code, never from the CLI."""
    import improvement_store as IM
    from improvement_assets import capture_source
    from improvement_blobs import RevisionBlobs
    from improvement_cases import CaseStore
    from improvement_evaluation import EVALUATOR_PIN
    from improvement_telemetry import NativeUsageRecorder
    from improvement_trial_context import ContextSource, capture_context
    from improvement_trial_file_sources import BrainFileFixtures
    from improvement_trial_host import HostContextStore, TARGET_FIELDS
    from improvement_trial_runner import TrialRunner
    from improvement_trials import TrialStore
    from improvement_usage import trial_usage
    from resonance_store import GoalStore, Principal

    root = options.output_root
    brain = root / 'brain'
    packs_state = root / 'state' / 'packs-state'
    codec = _new_codec(root)

    def seal(text):
        return 'enc:' + codec.encrypt(text.encode('utf-8')).decode('ascii')

    def unseal(text):
        return codec.decrypt(text.removeprefix('enc:').encode('ascii')).decode('utf-8')

    store = GoalStore(root / 'state' / 'resonance.sqlite3')
    assets = IM.ImprovementStore(store, RevisionBlobs(root / 'state' / 'assets', seal, unseal))
    owner = Principal('owner', 'synthetic-smoke-owner', str(brain))
    cases = CaseStore(assets)

    skill_file = brain / 'skills' / 'controlled-smoke' / 'SKILL.md'
    skill_file.parent.mkdir(parents=True)
    skill_file.write_bytes(_SKILL_TEXT)
    source, content = capture_source(brain, 'skill', 'controlled-smoke', pack_state_dir=packs_state)
    target = assets.capture(owner, source, content, event_key='smoke-capture-skill')
    bundle = assets.create_bundle(owner, [target['revision_id']], event_key='smoke-baseline-bundle')
    owner_file = brain / 'synthetic-owner.md'
    owner_file.write_bytes(_OWNER_TEXT)
    surface = {'kind': SURFACE, 'session_id': '', 'ordinary_dashboard_complete': False}

    def scoped_context(principal, requested_surface, targets):
        if principal != owner or requested_surface != surface:
            raise PermissionError('synthetic_smoke_scope_changed')
        sources = [ContextSource('synthetic-owner', brain, owner_file.name)]
        return capture_context(sources, surface=surface, complete_plan=True)

    def current_targets(principal, identifiers):
        if principal != owner or identifiers != [target['target_id']]:
            raise PermissionError('synthetic_smoke_target_changed')
        current, _ = capture_source(brain, 'skill', 'controlled-smoke', pack_state_dir=packs_state)
        row = next(item for item in assets.targets(owner) if item['id'] == target['target_id'])
        for field in _TARGET_ROW_FIELDS:
            row[field] = getattr(current, field)
        return [{field: row[field] for field in TARGET_FIELDS}]

    def unchanged_engine():
        engine = selected_engine()
        if engine != pin:
            raise IM.ConflictError('synthetic_smoke_selection_changed')
        return engine

    captured_at = datetime.now(timezone.utc).isoformat()
    metadata = {
        'timezone': 'UTC',
        'data_period': 'synthetic-smoke',
        'cutoff': captured_at,
        'schema': 'application/json',
        'freshness_policy': 'require_current_version',
    }
    refs = []
    expected = []
    for number, value in enumerate(_FIXTURE_VALUES, 1):
        fixture_file = brain / 'fixtures' / f'case-{number}.json'
        fixture_file.parent.mkdir(exist_ok=True)
        fixture_file.write_text(json.dumps({'value': value}), encoding='utf-8', newline='')
        refs.append('brain-file:' + fixture_file.relative_to(brain).as_posix())
        expected.append({'value': value})
    fixtures = BrainFileFixtures(dict.fromkeys(refs, metadata))
    host = HostContextStore(
        assets,
        context_capture=scoped_context,
        selected_engine=unchanged_engine,
        target_observer=current_targets,
        fixture_observer=fixtures,
    )
    binding = host.create(
        owner,
        'synthetic-smoke',
        surface,
        [target['target_id']],
        source_refs=refs,
        event_key='smoke-host-context',
    )
    inventory = {entry['source_ref']: entry for entry in fixtures(owner, refs)}
    checker_hash = hashlib.sha256(inspect.getsource(_checker).encode('utf-8')).hexdigest()
    saved_contract = cases.put_contract(
        owner, _contract(checker_hash, EVALUATOR_PIN), event_key='smoke-contract'
    )

    items = []
    snapshots = []
    for number, (ref, split) in enumerate(zip(refs, _SPLITS), 1):
        entry = inventory[ref]
        captured = fixtures.capture(owner, ref, expected_entry=entry)
        manifest = {
            **captured['manifest'],
            'grant_hash': binding['grant_hash'],
            'captured_at': captured_at,
        }
        snapshot = cases.put_snapshot(
            owner,
            manifest,
            captured['raw'],
            captured['fixture'],
            event_key=f'smoke-snapshot-{number}',
        )
        snapshots.append(
            {
                'snapshot_id': snapshot['snapshot_id'],
                'source_hash': entry['source_hash'],
                'fixture_hash': entry['fixture_hash'],
                'source_version': entry['source_version'],
            }
        )
        items.append(
            {
                'id': f'smoke-case-{number}',
                'family_key': f'synthetic-family-{number}',
                'split': split,
                'task': _CASE_TASK,
                'snapshot_ids': [snapshot['snapshot_id']],
                'answer': {'expected': expected[number - 1]},
                'evaluator_refs': ['synthetic-fixture'],
            }
        )
    case_set = cases.put_case_set(owner, items, _CASE_SEED, event_key='smoke-case-set')

    pins = {field: binding[field] for field in _PIN_FIELDS}
    pins.update(
        base_bundle_hash=bundle['manifest_hash'],
        candidate_bundle_hash=bundle['manifest_hash'],
        contract_hash=saved_contract['manifest_hash'],
        case_set_hash=case_set['manifest_hash'],
    )
    request = {
        'version': 1,
        'pins': pins,
        'case_set_id': case_set['case_set_id'],
        'case_id': 'smoke-case-1',
        'variant': 'baseline',
        'repeat': 1,
        'engine_config': pin,
        'baseline_context_hash': binding['baseline_context_hash'],
        'target_generations': binding['target_generations'],
        'deadline_at': time.time() + options.timeout_seconds,
    }
    trial_store = TrialStore(assets)
    # The caller verified the runtime already; check once more right before reserving.
    if capability.get('supported') is not True:
        raise PermissionError('synthetic_smoke_runtime_unavailable')
    host.live_guard(owner, request)
    trial = trial_store.reserve(owner, request, event_key='smoke-one-baseline')
    trial_id = trial['trial_id']
    runner = TrialRunner(
        trial_store,
        context_loader=host.context_loader,
        live_guard=host.live_guard,
        adapter_factory=adapter_factory,
        recorder_factory=NativeUsageRecorder,
        checker_registry={
            'synthetic-fixture': {'version': '1', 'hash': checker_hash, 'check': _checker}
        },
    )
    result = asyncio.run(runner.run(owner, trial_id))

    last = result['attempts'][-1]
    started = last['engine_at'] is not None
    report = _base_report()
    report.update(
        status=result['status'],
        reason=last['failure_reason'],
        pin=pin,
        inference_kind='synthetic_no_inference' if synthetic_no_inference else 'native',
        engine_start_marked=started,
        inference_attempted=not synthetic_no_inference and started,
        runtime_capability=_runtime_summary(capability, synthetic=synthetic_no_inference),
        trial={
            'trial_id': trial_id,
            'attempt': result['attempt'],
            'status': result['status'],
            'variant': 'baseline',
            'repeat': 1,
        },
        pins=pins,
        target=target,
        snapshots=snapshots,
        case_counts=case_set['counts'],
        usage=trial_usage(pins['experiment_id'], trial_id),
        encryption=_encryption_note(),
    )
    report['ledger'] = [
        {field: call.get(field) for field in _LEDGER_FIELDS} for call in trial_store.ledger.rows()
    ]
    try:
        receipt = trial_store.read_receipt(owner, trial_id, result['attempt'])
    except PermissionError:
        receipt = None
    report['observed'] = _observed(receipt)

    with contextlib.closing(store._conn()) as connection:
        trace = connection.execute(
            'SELECT sequence,kind,payload_hash FROM improvement_trial_observations WHERE trial_id=? ORDER BY sequence',
            (trial_id,),
        ).fetchall()
        stored_rows = connection.execute(
            'SELECT id,result_hash,blob_hash FROM improvement_trial_results WHERE trial_id=? ORDER BY created_at',
            (trial_id,),
        ).fetchall()
    outcome = result.get('result') or {}
    evaluation = outcome.get('evaluation') or {}
    report['evidence'] = {
        'database': 'state/resonance.sqlite3',
        'encrypted_blobs': 'state/assets',
        'trace_count': len(trace),
        'trace': [dict(step) for step in trace],
        'results': [dict(saved) for saved in stored_rows],
        'artifact_hash': outcome.get('artifact_hash'),
        'receipt_hash': IM._hash(receipt) if receipt else None,
        'verdict': outcome.get('verdict', 'unknown'),
        'evaluation': {
            field: evaluation.get(field, None if field == 'reason' else 'unknown')
            for field in _EVALUATION_FIELDS
        },
        'execution_checks': [
            {field: check.get(field) for field in ('id', 'verdict', 'reason')}
            for check in outcome.get('mandatory', [])
        ],
    }
    return report


# ---------- entry point ----------


def _cancelled_report(reason):
    return {**_base_report(), 'status': 'cancelled', 'reason': reason}


def _quietly(work, *args, **kwargs):
    # Server modules may print while loading; stdout is reserved for the one JSON report.
    with contextlib.redirect_stdout(io.StringIO()):
        return work(*args, **kwargs)


def _selected_run(options, report, synthetic):
    """Fill `report` in place as each step lands, so a failure part way keeps what was learned."""
    selection = _selection_module()
    report['requested'] = selection.read_selection(options.settings)
    from evidence_store import redact

    if redact(report['requested']) != report['requested']:
        raise ValueError('sensitive_selection_unavailable')
    pin = selection.create_pin(options.settings, options.cli)
    report['pin'] = pin
    if not options.live:
        report.update(status='dry_run', reason='live_flag_required')
        return report
    adapter_type = _adapter_type()
    workspace = options.output_root / 'state' / 'trials'
    capability = adapter_type(pin, workspace_root=workspace).verify()
    report['runtime_capability'] = _runtime_summary(capability, synthetic=synthetic)
    if capability.get('supported') is not True:
        report['reason'] = 'runtime_profile_unavailable'
        return report
    requested = report['requested']
    finished = _run_one(
        options,
        pin,
        capability,
        selected_engine=lambda: selection.create_pin(options.settings, options.cli),
        adapter_factory=adapter_type,
        synthetic_no_inference=synthetic,
    )
    finished['requested'] = requested
    return finished


def main(argv=None, *, _synthetic_no_inference=False):
    """The CLI always runs natively; the private test label has no command-line flag."""
    options = parser().parse_args(argv)
    try:
        _quietly(_prepare_root, options.output_root)
    except Exception as error:
        too_long = str(error) == 'smoke_output_path_too_long'
        reason = 'smoke_output_path_too_long' if too_long else 'fresh_private_output_required'
        print(json.dumps({**_base_report(), 'reason': reason}))
        return 2
    except (asyncio.CancelledError, KeyboardInterrupt):
        print(json.dumps(_cancelled_report('private_output_preparation_cancelled')))
        return 130
    report = _base_report()
    exit_code = 0
    try:
        report = _quietly(_selected_run, options, report, _synthetic_no_inference)
    except (asyncio.CancelledError, KeyboardInterrupt):
        _quietly(
            _recover_report,
            options.output_root,
            report,
            synthetic_no_inference=_synthetic_no_inference,
        )
        report.update(status='cancelled', reason='cancelled')
        exit_code = 130
    except Exception as error:
        report.update(status='unavailable', reason=_safe_reason(error))
        _quietly(
            _recover_report,
            options.output_root,
            report,
            synthetic_no_inference=_synthetic_no_inference,
        )
    text = _write_report(options.output_root, report)
    print(text)
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
