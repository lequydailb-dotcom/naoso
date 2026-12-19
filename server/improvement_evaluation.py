"""Trial acceptance run by the host over bounded, byte-exact UTF-8 copies of an artifact.

The callables in the registry are trusted data checkers that the host installed. Nothing here
loads an executable from an artifact, runs a command, or reads output as instructions. Coding
checkers would need their own isolated runtime and stay unsupported.
"""

import dataclasses
import hashlib
import os
import stat
import tempfile
from collections import abc
from pathlib import Path

import improvement_blobs as blobs
import improvement_cases as cases
import improvement_store as store
import team_acceptance as TA

_VERDICT_FAIL = 'fail'
_VERDICT_PASS = 'pass'
_VERDICT_UNKNOWN = 'unknown'
_REASON_BY_VERDICT = {
    _VERDICT_PASS: 'evaluated',
    _VERDICT_FAIL: 'criterion_failed',
}
_MAX_REFS = 100
_MAX_DECISIONS = 1000
_ID_CHARS = 128
_CHECKER_REASON_CHARS = 500


def _file_digest(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# Every source the verdicts depend on is pinned, so a change in any of them makes earlier
# evaluations distinguishable from new ones.
_PINNED_SOURCES = {
    'evaluator': __file__,
    'acceptance': TA.__file__,
    'artifact_guards': blobs.__file__,
    'contracts': cases.__file__,
    'canonical_json': store.__file__,
}
EVALUATOR_PIN = {
    'id': 'improvement-evaluation',
    'version': '1',
    'hash': store._hash({label: _file_digest(source) for label, source in _PINNED_SOURCES.items()}),
}


@dataclasses.dataclass(frozen=True)
class TrialArtifact:
    """What a checker is given: immutable data and a relative name, never the solver's files."""

    path: str  # relative name inside the output root
    sha256: str  # hex digest of `content`
    content: bytes  # the exact bytes read
    text: str  # the same bytes decoded as strict UTF-8


@dataclasses.dataclass(frozen=True)
class OwnerDecision:
    """Build these only from durable decisions the host has authorized, never from request JSON.

    Authentication, the append-only history and the compare-and-swap on decisions belong to the
    calling service. A request body that says actor=owner is not one of these host records.
    """

    case_id: str  # the case the owner judged
    criterion_id: str  # the owner_confirm criterion it answers
    output_hash: str  # sha256 of the artifact the owner saw
    contract_hash: str  # hash of the contract in force at the time
    verdict: str  # one of team_acceptance.VERDICTS


class _Unavailable(ValueError):
    """The artifact cannot be used; the message is the reason code put in the result."""


def _identity(info):
    """Device, inode, size and mtime: the fields compared across path stat and fstat."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, 'O_NOFOLLOW', 0)
    | getattr(os, 'O_BINARY', 0)
    | getattr(os, 'O_NONBLOCK', 0)
)


def _read_stable(target: Path):
    """(content, the four stat results) of one regular file, read through a single descriptor."""
    first = target.stat()
    if not stat.S_ISREG(first.st_mode):
        raise _Unavailable('invalid_artifact')
    if first.st_size > blobs.MAX_ASSET_BYTES:
        raise _Unavailable('artifact_too_large')
    with os.fdopen(os.open(target, _OPEN_FLAGS), 'rb') as stream:
        at_open = os.fstat(stream.fileno())
        if not stat.S_ISREG(at_open.st_mode):
            raise _Unavailable('invalid_artifact')
        data = stream.read(blobs.MAX_ASSET_BYTES + 1)
        at_end = os.fstat(stream.fileno())
    blobs.check_ancestry(target)
    last = target.stat()
    return data, (first, at_open, at_end, last)


def _unchanged(data, stats) -> bool:
    first, at_open, at_end, last = stats
    # On Windows the path stat and fstat give ctime different meanings, so ctime is only
    # compared within the same API while device/inode/size/mtime are compared across both.
    same_file = _identity(first) == _identity(at_open) == _identity(at_end) == _identity(last)
    return (
        len(data) <= blobs.MAX_ASSET_BYTES
        and same_file
        and first.st_ctime_ns == last.st_ctime_ns
        and at_open.st_ctime_ns == at_end.st_ctime_ns
    )


def _artifact(root, relative_path):
    """The artifact `relative` under `root` as a TrialArtifact; refuses with _Unavailable(reason)."""
    base = Path(root).absolute()
    target = base / relative_path
    try:
        blobs.check_ancestry(target)
        if not base.is_dir():
            raise _Unavailable('missing_artifact')
        data, stats = _read_stable(target)
        if not _unchanged(data, stats):
            raise _Unavailable('artifact_changed')
        decoded = data.decode('utf-8', errors='strict')
    except _Unavailable:
        raise
    except FileNotFoundError as exc:
        raise _Unavailable('missing_artifact') from exc
    except UnicodeError as exc:
        raise _Unavailable('artifact_not_utf8') from exc
    except (blobs.AssetUnavailable, OSError, RuntimeError) as exc:
        raise _Unavailable('artifact_unavailable') from exc
    return TrialArtifact(relative_path, hashlib.sha256(data).hexdigest(), data, decoded)


def _summary(values):
    """fail beats unknown beats pass; nothing at all counts as unknown."""
    seen = list(values)
    if _VERDICT_FAIL in seen:
        return _VERDICT_FAIL
    if seen and _VERDICT_UNKNOWN not in seen:
        return _VERDICT_PASS
    return _VERDICT_UNKNOWN


def _category_summary(rows, category):
    return _summary(row['verdict'] for row in rows if row['category'] == category)


def _manifest(artifact):
    if not artifact:
        return []
    return [{'path': artifact.path, 'sha256': artifact.sha256, 'size': len(artifact.content)}]


def _result(contract, case, criteria_rows, artifact=None, reason=None):
    mandatory = _category_summary(criteria_rows, 'mandatory')
    business = _category_summary(criteria_rows, 'business')
    overall = _summary((mandatory, business))
    metric = contract['primary_metric']
    primary_row = next(row for row in criteria_rows if row['id'] == metric['criterion_id'])
    return {
        'version': 1,
        'case_id': case['id'],
        'contract_hash': store._hash(contract),
        'evaluator': dict(EVALUATOR_PIN),
        'verdict': overall,
        'mandatory_verdict': mandatory,
        'business_verdict': business,
        'reason': reason or _REASON_BY_VERDICT.get(overall, 'criterion_unknown'),
        'output_hash': artifact.sha256 if artifact else None,
        'output_manifest': _manifest(artifact),
        'primary_metric': {**metric, 'verdict': primary_row['verdict']},
        'criteria': criteria_rows,
    }


def _row(criterion, verdict, why, evidence=None):
    row = {key: criterion[key] for key in ('id', 'kind', 'category', 'critical')}
    row.update(verdict=verdict, reason=why, evidence=evidence or {})
    return row


def _all_unknown(contract, private, reason):
    """Every criterion unknown for one shared reason."""
    rows = [_row(criterion, _VERDICT_UNKNOWN, reason) for criterion in contract['criteria']]
    return _result(contract, private, rows, reason=reason)


def _owner_verdict(criterion, private, artifact, contract_hash, decisions):
    """The latest owner decision on this case and criterion, if it is for these exact bytes."""
    latest = None
    for decision in decisions:
        if decision.case_id == private['id'] and decision.criterion_id == criterion['id']:
            latest = decision
    if latest is None:
        return _VERDICT_UNKNOWN, 'owner_confirmation_required'
    current = latest.output_hash == artifact.sha256 and latest.contract_hash == contract_hash
    if not current:
        return _VERDICT_UNKNOWN, 'stale_version'
    return latest.verdict, 'owner_decision'


def _registered(entry, config) -> bool:
    """The registry entry is exactly {version, hash, check} and matches the criterion's pin."""
    return (
        isinstance(entry, abc.Mapping)
        and set(entry) == {'version', 'hash', 'check'}
        and entry['version'] == config['version']
        and entry['hash'] == config['hash']
        and callable(entry['check'])
    )


def _host_checker_verdict(config, private, artifact, registry):
    name = config['checker_id']
    # A checker the case does not reference is never looked up in the registry.
    entry = registry.get(name) if name in private['evaluator_refs'] else None
    if not _registered(entry, config):
        return _VERDICT_UNKNOWN, 'checker_unavailable'
    try:
        outcome = cases._frozen(entry['check'](artifact, cases._frozen(private['answer'])))
        well_formed = (
            isinstance(outcome, dict)
            and not set(outcome) - {'verdict', 'reason'}
            and outcome.get('verdict') in TA.VERDICTS
        )
        if not well_formed:
            return _VERDICT_UNKNOWN, 'invalid_checker_result'
        said = outcome.get('reason', 'host_checker')
        cases._text(said, _CHECKER_REASON_CHARS)
    except Exception:
        # Neither the private answer nor the checker's exception text may turn into evidence.
        return _VERDICT_UNKNOWN, 'checker_error'
    return outcome['verdict'], said


def _structural(kind, config, copy_root, evidence):
    """A team_acceptance check over the host copy; adds its deterministic findings to `evidence`."""
    try:
        cases.output_path(config['path'])
        prepared = TA.clean_criteria([{'kind': kind, **config}])[0]
        verdict, found = TA.check_one(prepared, copy_root)
    except (ValueError, OSError):
        return _VERDICT_UNKNOWN, 'structural_checker_unavailable'
    # The temporary copy's mtime says nothing about the trial product, so only the stable
    # findings are kept next to the raw output hash.
    for key in ('detail', 'chars'):
        if key in found:
            evidence[key] = found[key]
    return verdict, 'structural_check'


def _judge(criterion, private, artifact, registry, decisions, contract_hash, copy_root, evidence):
    kind, config = criterion['kind'], criterion['config']
    if kind == 'command_ok':
        return _VERDICT_UNKNOWN, 'checker_isolation_unavailable'
    if kind == 'host_checker':
        return _host_checker_verdict(config, private, artifact, registry)
    if config.get('path', artifact.path) != artifact.path:
        return _VERDICT_UNKNOWN, 'undeclared_artifact'
    if kind == 'owner_confirm':
        return _owner_verdict(criterion, private, artifact, contract_hash, decisions)
    return _structural(kind, config, copy_root, evidence)


def _criteria_rows(contract, private, artifact, registry, decisions):
    contract_hash = store._hash(contract)
    outcome_rows = []
    # team_acceptance only ever reads this copy made by the host: it is not handed the solver's
    # workspace or anything that runs commands, and every criterion sees the same bytes.
    with tempfile.TemporaryDirectory(prefix='improvement-check-') as scratch:
        copy_root = Path(scratch)
        placed = copy_root / artifact.path
        placed.parent.mkdir(parents=True, exist_ok=True)
        placed.write_bytes(artifact.content)
        for criterion in contract['criteria']:
            evidence = {
                'path': artifact.path,
                'sha256': artifact.sha256,
                'size': len(artifact.content),
            }
            verdict, why = _judge(
                criterion,
                private,
                artifact,
                registry,
                decisions,
                contract_hash,
                copy_root,
                evidence,
            )
            outcome_rows.append(_row(criterion, verdict, why, evidence))
    return outcome_rows


def _check_case(private):
    cases._fields(private, {'id', 'answer', 'evaluator_refs'})
    case_id = private['id']
    if not (isinstance(case_id, str) and cases._ID.fullmatch(case_id)):
        raise ValueError('invalid_trial_case')
    refs = private['evaluator_refs']
    if not (isinstance(refs, list) and len(refs) <= _MAX_REFS):
        raise ValueError('invalid_case_evaluators')
    for ref in refs:
        cases._text(ref, _ID_CHARS)
    answer_size = len(store._json(private['answer']).encode('utf-8'))
    if answer_size > blobs.MAX_ASSET_BYTES:
        raise ValueError('case_answer_too_large')


def _check_decisions(decisions):
    if not (isinstance(decisions, (list, tuple)) and len(decisions) <= _MAX_DECISIONS):
        raise ValueError('invalid_owner_decisions')
    for decision in decisions:
        trusted = isinstance(decision, OwnerDecision) and decision.verdict in TA.VERDICTS
        if not trusted:
            raise ValueError('invalid_owner_decision')
        cases._text(decision.case_id, _ID_CHARS)
        cases._text(decision.criterion_id, _ID_CHARS)
        cases._digest(decision.output_hash)
        cases._digest(decision.contract_hash)


def evaluate_trial(
    contract, artifact_root, case_private, checker_registry, *, owner_decisions=()
) -> dict:
    """Evaluate a CaseStore private projection with data-only checkers pinned by the host.

    ``checker_registry[id]`` is ``{version, hash, check}``, and ``check(TrialArtifact, answer)``
    returns ``{verdict, reason?}``. The callables and their pins belong to the host: command
    strings or paths supplied by a caller never become runnable checkers here.
    ``owner_decisions`` takes only OwnerDecision records from authorized history. Nothing here
    grants authorization, and case answers are never read as approvals.
    """
    frozen_contract = cases._frozen(contract)
    private = cases._frozen(case_private)
    cases._contract(frozen_contract)
    _check_case(private)
    if not isinstance(checker_registry, abc.Mapping):
        raise ValueError('invalid_checker_registry')
    _check_decisions(owner_decisions)
    if frozen_contract['evaluator'] != EVALUATOR_PIN:
        return _all_unknown(frozen_contract, private, 'unsupported_evaluator')
    try:
        artifact = _artifact(artifact_root, frozen_contract['output']['path'])
    except _Unavailable as exc:
        return _all_unknown(frozen_contract, private, str(exc))
    try:
        rows = _criteria_rows(frozen_contract, private, artifact, checker_registry, owner_decisions)
    except OSError:
        return _all_unknown(frozen_contract, private, 'evaluation_storage_unavailable')
    # The artifact is read once more: anything that changed it during the checks voids them.
    try:
        still_same = _artifact(artifact_root, artifact.path).sha256 == artifact.sha256
    except _Unavailable:
        still_same = False
    if not still_same:
        return _all_unknown(frozen_contract, private, 'artifact_changed')
    return _result(frozen_contract, private, rows, artifact)
