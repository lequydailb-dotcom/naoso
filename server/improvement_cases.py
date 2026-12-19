"""Pinned trial contracts, encrypted snapshots and host-private qualification inputs.

A self-improvement trial needs three kinds of fixed input before any engine runs:

- a CONTRACT: what the output must be and how it is judged (validated here, stored by hash);
- SNAPSHOTS: the source data a case reads, kept as encrypted blobs plus a manifest that says
  where it came from, which period it covers and whether it is fresh enough to use;
- a CASE SET: the cases themselves, split into tuning, qualification and regression.

Qualification cases are the held-out exam. A family of cases that the improver has already
seen (exposed during tuning) can never be used to qualify, and a qualification family is
claimed once and consumed once. The SQL below keeps those rules inside one transaction.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import improvement_store as IM
from improvement_blobs import MAX_ASSET_BYTES

_HASH = re.compile(r'[0-9a-f]{64}')
_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}')
# Every field a source snapshot manifest carries; all of them are required.
_SNAPSHOT_KEYS = frozenset(
    (
        'version source_ref source_version captured_at timezone data_period cutoff schema '
        'grant_hash freshness redaction sufficient_source'
    ).split()
)
# What a qualification reservation pins: the experiment, both bundles, the contract, the case
# set, the engine settings, the source grant, the policy version and the scope.
_PIN_KEYS = frozenset(
    (
        'experiment_id base_bundle_hash candidate_bundle_hash contract_hash case_set_hash '
        'engine_config_hash grant_hash policy_version scope_hash'
    ).split()
)
_CONTRACT_KEYS = frozenset(
    (
        'version objective output criteria primary_metric evaluator unknown_conditions '
        'output_hash_policy'
    ).split()
)
_OUTPUT_KEYS = frozenset(('kind', 'path', 'media_type'))
_CRITERION_KEYS = frozenset(('id', 'category', 'critical', 'description', 'kind', 'config'))
_CATEGORIES = ('mandatory', 'business')
_SPLITS = ('tuning', 'qualification', 'regression')
# Checks the host runs itself; their configuration stays private to the evaluator.
_PRIVATE_KINDS = ('host_checker', 'command_ok')
# Checks described in the open: kind -> (required config fields, optional config fields).
_OPEN_KINDS = {
    'file_exists': ({'path'}, set()),
    'file_contains': ({'path'}, {'min_chars', 'must_contain'}),
    'json_keys': ({'path', 'keys'}, set()),
    'owner_confirm': (set(), {'path', 'target'}),
}
# Device names Windows refuses as a file name, with or without an extension.
_WINDOWS_DEVICE = re.compile(
    r'(?:con|prn|aux|nul|conin\$|conout\$|com[1-9¹²³]|lpt[1-9¹²³])', re.IGNORECASE
)
_UNAVAILABLE = 'trial_record_unavailable'


# ---------------------------------------------------------------- small validators


def _frozen(data):
    """A deep copy that is guaranteed to be plain JSON."""
    try:
        encoded = IM._json(data)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError('invalid_trial_json') from error
    return json.loads(encoded)


def _fields(record, required, optional=()):
    """`record` is a dict holding every required key and nothing outside required + optional."""
    if not isinstance(record, dict):
        raise ValueError('invalid_trial_fields')
    keys, needed = set(record), set(required)
    if keys - needed - set(optional) or not needed <= keys:
        raise ValueError('invalid_trial_fields')


def _text(text, limit=1000):
    usable = isinstance(text, str) and text.strip() and len(text) <= limit
    if not usable or '\x00' in text:
        raise ValueError('invalid_trial_text')
    return text


def _digest(candidate):
    if not (isinstance(candidate, str) and _HASH.fullmatch(candidate)):
        raise ValueError('invalid_trial_hash')


def _bad_path_segment(segment: str) -> bool:
    if segment in ('', '.', '..') or segment.endswith(('.', ' ')):
        return True
    stem = segment.split('.', 1)[0].rstrip(' ')
    return bool(_WINDOWS_DEVICE.fullmatch(stem))


def output_path(path):
    """A relative output path that names the same file on Windows and on Unix."""
    if not isinstance(path, str) or not path or len(path.encode('utf-8')) > 400:
        raise ValueError('invalid_trial_output_path')
    if any(ch in '\\<>:"|?*' or ord(ch) < 32 for ch in path):
        raise ValueError('invalid_trial_output_path')
    if any(_bad_path_segment(segment) for segment in path.split('/')):
        raise ValueError('invalid_trial_output_path')
    return path


def _version_one(value) -> bool:
    return type(value) is int and value == 1


def _check_output(output):
    """The declared output: one text file at a portable relative path."""
    _fields(output, _OUTPUT_KEYS)
    if output['kind'] != 'text':
        raise ValueError('unsupported_trial_output_kind')
    output_path(output['path'])
    _text(output['media_type'], 128)


def _check_criteria_list(items):
    if not isinstance(items, list) or not 1 <= len(items) <= 12:
        raise ValueError('invalid_trial_criteria')


def _check_identity(item, seen: set):
    """A criterion's id is well formed and unique, its category known, `critical` a bool."""
    ident = item['id']
    if not isinstance(ident, str) or not _ID.fullmatch(ident) or ident in seen:
        raise ValueError('invalid_trial_criterion')
    if item['category'] not in _CATEGORIES or type(item['critical']) is not bool:
        raise ValueError('invalid_trial_criterion')


def _string_list_ok(items, most: int, longest: int) -> bool:
    if not isinstance(items, list) or len(items) > most:
        return False
    return all(isinstance(item, str) and item and len(item) <= longest for item in items)


def _check_open_config(kind, config):
    """Configuration of a check described in the open, the same way a team acceptance criterion
    is cleaned (team_acceptance.clean_criteria)."""
    if not isinstance(kind, str) or kind not in _OPEN_KINDS:
        raise ValueError('unsupported_trial_criterion')
    _fields(config, *_OPEN_KINDS[kind])
    import team_acceptance as TA

    path = config.get('path')
    if 'path' in config and (not isinstance(path, str) or len(path) > 400):
        raise ValueError('invalid_trial_output_path')
    for field, most, longest in (('keys', 20, 100), ('must_contain', 10, 200)):
        if field in config and not _string_list_ok(config[field], most, longest):
            raise ValueError('invalid_trial_criterion_config')
    if 'min_chars' in config:
        floor = config['min_chars']
        if type(floor) is not int or floor < 0:
            raise ValueError('invalid_trial_criterion_config')
    TA.clean_criteria([{'kind': kind, **config}])


def _check_versioned_ref(ref):
    """{id, version, hash} naming a checker or an evaluator."""
    _fields(ref, {'id', 'version', 'hash'})
    _text(ref['id'], 128)
    _text(ref['version'], 128)
    _digest(ref['hash'])


# ---------------------------------------------------------------- contracts


def _contract(contract):
    """Validate a full (private) trial contract. Raises ValueError naming the first problem."""
    _fields(contract, _CONTRACT_KEYS)
    if not _version_one(contract['version']) or contract['output_hash_policy'] != 'raw_sha256':
        raise ValueError('unsupported_trial_contract')
    _text(contract['objective'], 4000)
    _check_output(contract['output'])
    listed = contract['criteria']
    _check_criteria_list(listed)
    seen, categories = set(), set()
    for criterion in listed:
        _fields(criterion, _CRITERION_KEYS)
        _text(criterion['description'], 2000)
        _check_identity(criterion, seen)
        seen.add(criterion['id'])
        categories.add(criterion['category'])
        kind, config = criterion['kind'], criterion['config']
        # A business criterion must be judged by something outside the solver's own output.
        if criterion['category'] == 'business' and kind not in (*_PRIVATE_KINDS, 'owner_confirm'):
            raise ValueError('business_evaluator_required')
        if kind in _PRIVATE_KINDS:
            _fields(config, {'checker_id', 'version', 'hash'})
            _text(config['checker_id'], 128)
            _text(config['version'], 128)
            _digest(config['hash'])
        else:
            _check_open_config(kind, config)
    if categories != set(_CATEGORIES):
        raise ValueError('business_criteria_required')
    metric = contract['primary_metric']
    _fields(metric, {'criterion_id', 'direction', 'aggregation'})
    business_ids = {item['id'] for item in listed if item['category'] == 'business'}
    target = metric['criterion_id']
    if not isinstance(target, str) or target not in business_ids:
        raise ValueError('unsupported_trial_metric')
    if metric['direction'] not in ('higher', 'lower') or metric['aggregation'] != 'all_pass':
        raise ValueError('unsupported_trial_metric')
    _check_versioned_ref(contract['evaluator'])
    unknown = contract['unknown_conditions']
    if not isinstance(unknown, list) or not unknown:
        raise ValueError('unknown_conditions_required')
    for phrase in unknown:
        _text(phrase, 128)
    IM._json(contract)


def public_contract(private):
    """The owner-facing view of a contract: acceptance intent kept, evaluator internals hidden."""
    contract = _frozen(private)
    _contract(contract)
    shown = []
    for item in contract['criteria']:
        entry = {key: item[key] for key in ('id', 'category', 'critical', 'description')}
        if item['kind'] in _PRIVATE_KINDS:
            entry['kind'] = 'independent_check'
        else:
            entry['kind'] = item['kind']
            entry['config'] = item['config']
        shown.append(entry)
    return {
        'version': contract['version'],
        'objective': contract['objective'],
        'output': contract['output'],
        'criteria': shown,
    }


def validate_public_contract(public):
    """Check a public contract; private evaluator material is refused even when the caller
    recomputed the public hash to match."""
    public = _frozen(public)
    _fields(public, {'version', 'objective', 'output', 'criteria'})
    if not _version_one(public['version']):
        raise ValueError('unsupported_public_trial_contract')
    _text(public['objective'], 4000)
    _check_output(public['output'])
    _check_criteria_list(public['criteria'])
    seen, categories = set(), set()
    for item in public['criteria']:
        _fields(item, _CRITERION_KEYS - {'config'}, {'config'})
        _check_identity(item, seen)
        seen.add(item['id'])
        categories.add(item['category'])
        _text(item['description'], 2000)
        kind = item['kind']
        if kind == 'independent_check':
            # The public view of a private check never carries its configuration.
            if 'config' in item:
                raise ValueError('private_trial_checker_material')
            continue
        known = isinstance(kind, str) and kind in _OPEN_KINDS
        if not known or (item['category'] == 'business' and kind != 'owner_confirm'):
            raise ValueError('invalid_public_trial_criterion')
        config = item.get('config')
        _fields(config, *_OPEN_KINDS[kind])
        import team_acceptance as TA

        TA.clean_criteria([{'kind': kind, **config}])
    if categories != set(_CATEGORIES):
        raise ValueError('business_criteria_required')
    return public


def _check_cases_shape(batch, seed):
    if not isinstance(batch, list) or not 1 <= len(batch) <= 1000 or type(seed) is not int:
        raise ValueError('invalid_trial_cases')


def _check_snapshot_refs(refs):
    """1 to 100 distinct snapshot ids."""
    if not isinstance(refs, list) or not refs or len(refs) > 100:
        raise ValueError('invalid_case_sources')
    if any(not isinstance(ref, str) for ref in refs) or len(set(refs)) != len(refs):
        raise ValueError('invalid_case_sources')


# ---------------------------------------------------------------- the store


class CaseStore:
    """Contracts, snapshots, case sets and qualification reservations of one improvement store."""

    def __init__(self, assets):
        self.assets, self.store, self.blobs = assets, assets.store, assets.blobs

    # ---------- shared plumbing ----------

    def _require_readable(self):
        """Reads need schema version 2; an older database has nothing to hand out."""
        if IM._schema_version(self.store) < 2:
            raise PermissionError(_UNAVAILABLE)

    def _reader(self, principal):
        """The caller's brain, once the store is known to be readable."""
        brain_id = IM._brain(principal)
        self._require_readable()
        return brain_id

    def _reading(self):
        return closing(self.store._conn())

    def _writing(self):
        return self.store._Tx(self.store)

    @staticmethod
    def _row(db, table, brain_id, record_id):
        found = db.execute(
            f'SELECT * FROM {table} WHERE id=? AND brain_id=?', (record_id, brain_id)
        ).fetchone()
        if found:
            return found
        raise PermissionError(_UNAVAILABLE)

    @staticmethod
    def _enabled(db, brain_id):
        policy = IM.ImprovementStore._policy(db, brain_id)
        if policy['mode'] == 'off':
            raise PermissionError('improvement_disabled')

    def _event(self, db, principal, event_key, operation, payload, outcome):
        IM.ImprovementStore._event(db, principal, event_key, operation, payload, outcome)

    def _own_transaction(self, db):
        """Accept only a transaction that is open right now on this store's own database file."""
        if type(db) is not sqlite3.Connection or not db.in_transaction:
            raise ValueError('case_store_transaction_required')
        attached = db.execute('PRAGMA database_list').fetchall()
        mine = getattr(self.store, 'path', None)
        if mine is None or len(attached) != 1:
            raise ValueError('case_store_transaction_mismatch')
        only = attached[0]
        if only[1] != 'main' or Path(only[2]).resolve() != Path(mine).resolve():
            raise ValueError('case_store_transaction_mismatch')

    # ---------- contracts and snapshots (content addressed) ----------

    def _put(self, principal, table, prefix, record, event_key, write_row=None):
        IM._brain(principal)
        IM.ensure(self.store)
        with self._writing() as db:
            return self._put_in(db, principal, table, prefix, record, event_key, write_row)

    def _put_in(self, db, principal, table, prefix, record, event_key, write_row=None):
        """Store `record` once per brain (same content, same id) and record the event.

        `write_row(db, id, fresh)` writes the row itself and adds fields to the outcome;
        without it a plain five-column row is inserted for new content."""
        self._own_transaction(db)
        brain_id = IM._brain(principal)
        manifest_hash = IM._hash(record)
        earlier = IM.ImprovementStore._replay(db, brain_id, event_key, prefix, record)
        if earlier is not None:
            return earlier
        self._enabled(db, brain_id)
        existing = db.execute(
            f'SELECT id FROM {table} WHERE brain_id=? AND manifest_hash=?',
            (brain_id, manifest_hash),
        ).fetchone()
        fresh = existing is None
        record_id = prefix + '_' + secrets.token_hex(12) if fresh else existing['id']
        id_field = 'contract_id' if prefix == 'ic' else 'snapshot_id'
        outcome = {id_field: record_id, 'manifest_hash': manifest_hash}
        if write_row is not None:
            outcome.update(write_row(db, record_id, fresh))
        elif fresh:
            row = (record_id, brain_id, manifest_hash, IM._json(record), time.time())
            db.execute(f'INSERT INTO {table} VALUES(?,?,?,?,?)', row)
        self._event(db, principal, event_key, prefix, record, outcome)
        return outcome

    def put_contract(self, principal, contract, *, event_key):
        IM._brain(principal)
        frozen = _frozen(contract)
        _contract(frozen)
        return self._put(principal, 'improvement_contracts', 'ic', frozen, event_key)

    def get_contract(self, principal, contract_id):
        brain_id = self._reader(principal)
        with self._reading() as db:
            row = self._row(db, 'improvement_contracts', brain_id, contract_id)
            return {
                'contract_id': row['id'],
                'manifest_hash': row['manifest_hash'],
                'contract': json.loads(row['contract_json']),
            }

    def put_snapshot(self, principal, manifest, raw: bytes, fixture: bytes, *, event_key):
        self._snapshot_inputs(principal, manifest, raw, fixture)
        IM.ensure(self.store)
        with self._writing() as db:
            return self._put_snapshot_in(db, principal, manifest, raw, fixture, event_key=event_key)

    @staticmethod
    def _snapshot_inputs(principal, declared, raw, fixture):
        """Validate one snapshot. Returns (the brain, manifest, source hash, fixture hash, status,
        the meta as pinned)."""
        brain_id = IM._brain(principal)
        meta = _frozen(declared)
        _fields(meta, _SNAPSHOT_KEYS)
        shape_ok = (
            _version_one(meta['version'])
            and type(meta['sufficient_source']) is bool
            and meta['freshness'] in ('current', 'stale')
            and isinstance(raw, bytes)
            and isinstance(fixture, bytes)
        )
        if not shape_ok or max(len(raw), len(fixture)) > MAX_ASSET_BYTES:
            raise ValueError('invalid_source_snapshot')
        for field in _SNAPSHOT_KEYS - {'version', 'sufficient_source'}:
            _text(meta[field])
        _digest(meta['grant_hash'])
        # Times must be unambiguous: a real zone name, and offsets on both timestamps.
        try:
            ZoneInfo(meta['timezone'])
            for field in ('captured_at', 'cutoff'):
                if datetime.fromisoformat(meta[field]).utcoffset() is None:
                    raise ValueError('timezone_required')
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise ValueError('invalid_source_time') from error
        # The solver reads fixtures as text, so a fixture has to be strict UTF-8 already.
        fixture.decode('utf-8', errors='strict')
        import hashlib

        source_hash = hashlib.sha256(raw).hexdigest()
        fixture_hash = hashlib.sha256(fixture).hexdigest()
        usable = meta['sufficient_source'] and meta['freshness'] == 'current'
        status = 'sufficient' if usable else 'insufficient_source'
        pinned = dict(meta, source_hash=source_hash, fixture_hash=fixture_hash, status=status)
        return brain_id, meta, source_hash, fixture_hash, status, pinned

    def _put_snapshot_in(self, db, principal, manifest, raw: bytes, fixture: bytes, *, event_key):
        self._own_transaction(db)
        checked = self._snapshot_inputs(principal, manifest, raw, fixture)
        brain_id, manifest, source_hash, fixture_hash, status, pinned = checked
        hashes = {'source_hash': source_hash, 'fixture_hash': fixture_hash, 'status': status}

        def store_new(db, record_id, fresh):
            if not fresh:
                return dict(hashes)
            for blob in (raw, fixture):
                self.blobs.write(brain_id, blob)
            values = (
                record_id,
                brain_id,
                IM._hash(pinned),
                IM._json(manifest),
                source_hash,
                fixture_hash,
                status,
                time.time(),
            )
            db.execute('INSERT INTO improvement_snapshots VALUES(?,?,?,?,?,?,?,?)', values)
            return dict(hashes)

        return self._put_in(
            db, principal, 'improvement_snapshots', 'is', pinned, event_key, store_new
        )

    def get_snapshot(self, principal, snapshot_id):
        brain_id = self._reader(principal)
        with self._reading() as db:
            row = self._row(db, 'improvement_snapshots', brain_id, snapshot_id)
            view = {'snapshot_id': row['id'], 'manifest_hash': row['manifest_hash']}
            view['manifest'] = json.loads(row['manifest_json'])
            for column in ('source_hash', 'fixture_hash', 'status'):
                view[column] = row[column]
            return view

    # ---------- case sets ----------

    def put_case_set(self, principal, cases, seed, *, event_key):
        IM._brain(principal)
        frozen = _frozen(cases)
        _check_cases_shape(frozen, seed)
        IM.ensure(self.store)
        with self._writing() as db:
            outcome, _created = self._put_case_set_in(
                db, principal, frozen, seed, event_key=event_key
            )
            return outcome

    def _public_case(self, db, brain_id, case, seen_ids, seen_families, seen_sources):
        """Validate one case and return (its stored row without the answer, the answer bytes)."""
        _fields(
            case, {'id', 'family_key', 'split', 'task', 'snapshot_ids', 'answer', 'evaluator_refs'}
        )
        ident = case['id']
        if not isinstance(ident, str) or not _ID.fullmatch(ident) or ident in seen_ids:
            raise ValueError('invalid_trial_case')
        if case['split'] not in _SPLITS:
            raise ValueError('invalid_trial_case')
        _text(case['family_key'], 500)
        _text(case['task'], MAX_ASSET_BYTES)
        if case['family_key'] in seen_families:
            raise ValueError('duplicate_case_family')
        snapshot_ids = case['snapshot_ids']
        _check_snapshot_refs(snapshot_ids)
        evaluators = case['evaluator_refs']
        if not isinstance(evaluators, list) or len(evaluators) > 100:
            raise ValueError('invalid_case_evaluators')
        for evaluator_ref in evaluators:
            _text(evaluator_ref, 128)
        # Fingerprints tie a case to its family and to every source it reads, so the same data
        # can never sit in tuning and in qualification at once.
        fingerprints = {'family:' + IM._hash(case['family_key'])}
        for snapshot_id in snapshot_ids:
            snapshot = self._row(db, 'improvement_snapshots', brain_id, snapshot_id)
            if snapshot['status'] != 'sufficient':
                raise ValueError('insufficient_source')
            source_hash = snapshot['source_hash']
            if source_hash in seen_sources:
                raise ValueError('duplicate_case_source')
            seen_sources.add(source_hash)
            # Reading proves both blobs are still present and decrypt for this brain.
            for content_hash in {source_hash, snapshot['fixture_hash']}:
                self.blobs.read(brain_id, content_hash)
            fingerprints.add('source:' + source_hash)
        answer_bytes = IM._json(case['answer']).encode('utf-8')
        if len(answer_bytes) > MAX_ASSET_BYTES:
            raise ValueError('case_answer_too_large')
        stored = {key: item for key, item in case.items() if key != 'answer'}
        stored['answer_hash'] = IM._hash(case['answer'])
        stored['fingerprints'] = sorted(fingerprints)
        return stored, answer_bytes

    def _insert_case_set(self, db, brain_id, set_id, manifest_hash, manifest, answers):
        db.execute(
            'INSERT INTO improvement_case_sets VALUES(?,?,?,?,?)',
            (set_id, brain_id, manifest_hash, IM._json(manifest), time.time()),
        )
        for row in manifest['cases']:
            case_id, split = row['id'], row['split']
            self.blobs.write(brain_id, answers[case_id])
            db.execute(
                'INSERT INTO improvement_cases VALUES(?,?,?,?,?)',
                (set_id, case_id, brain_id, split, IM._json(row)),
            )
            for snapshot_id in row['snapshot_ids']:
                db.execute(
                    'INSERT INTO improvement_case_sources VALUES(?,?,?,?)',
                    (set_id, case_id, brain_id, snapshot_id),
                )
            for token in row['fingerprints']:
                db.execute(
                    'INSERT INTO improvement_case_families VALUES(?,?,?,?,?)',
                    (set_id, case_id, brain_id, token, split),
                )

    def _put_case_set_in(self, db, principal, cases, seed, *, event_key):
        """Returns (outcome, whether a new case set was written)."""
        self._own_transaction(db)
        brain_id = IM._brain(principal)
        batch = _frozen(cases)
        _check_cases_shape(batch, seed)
        self._enabled(db, brain_id)
        stored_rows, answers = [], {}
        seen_ids, seen_families, seen_sources = set(), set(), set()
        for case in batch:
            stored, answer = self._public_case(
                db, brain_id, case, seen_ids, seen_families, seen_sources
            )
            answers[case['id']] = answer
            stored_rows.append(stored)
            seen_ids.add(case['id'])
            seen_families.add(case['family_key'])
        manifest = {'version': 1, 'seed': seed, 'cases': stored_rows}
        earlier = IM.ImprovementStore._replay(db, brain_id, event_key, 'case_set', manifest)
        if earlier is not None:
            return earlier, False
        manifest_hash = IM._hash(manifest)
        existing = db.execute(
            'SELECT id FROM improvement_case_sets WHERE brain_id=? AND manifest_hash=?',
            (brain_id, manifest_hash),
        ).fetchone()
        created = existing is None
        if created:
            set_id = 'ics_' + secrets.token_hex(12)
            self._insert_case_set(db, brain_id, set_id, manifest_hash, manifest, answers)
        else:
            set_id = existing['id']
        counts = {split: 0 for split in _SPLITS}
        for row in stored_rows:
            counts[row['split']] += 1
        outcome = {'case_set_id': set_id, 'manifest_hash': manifest_hash, 'counts': counts}
        self._event(db, principal, event_key, 'case_set', manifest, outcome)
        return outcome, created

    def _case(self, db, brain_id, set_id, case_id):
        found = db.execute(
            'SELECT case_json FROM improvement_cases WHERE case_set_id=? AND id=? AND brain_id=?',
            (set_id, case_id, brain_id),
        ).fetchone()
        if not found:
            raise PermissionError(_UNAVAILABLE)
        return json.loads(found['case_json'])

    def _solver(self, db, brain_id, case_row):
        """What the solver may see of a case: the task and the fixtures, never the answer."""
        shown = []
        for snapshot_id in case_row['snapshot_ids']:
            snapshot = self._row(db, 'improvement_snapshots', brain_id, snapshot_id)
            manifest = json.loads(snapshot['manifest_json'])
            source_hash, fixture_hash = snapshot['source_hash'], snapshot['fixture_hash']
            original = self.blobs.read(brain_id, source_hash)
            # An unredacted fixture is the source itself: no second read.
            if source_hash == fixture_hash:
                content = original
            else:
                content = self.blobs.read(brain_id, fixture_hash)
            origin = ('source_version', 'data_period', 'timezone', 'cutoff', 'schema')
            shown.append(
                {
                    'snapshot_id': snapshot_id,
                    'hash': fixture_hash,
                    'source': {key: manifest[key] for key in origin},
                    'content': content.decode('utf-8'),
                }
            )
        return {'id': case_row['id'], 'task': case_row['task'], 'fixtures': shown}

    def solver_case(self, principal, case_set_id, case_id):
        brain_id = self._reader(principal)
        with self._reading() as db:
            case = self._case(db, brain_id, case_set_id, case_id)
            return self._solver(db, brain_id, case)

    def evaluator_case(self, principal, case_set_id, case_id):
        brain_id = self._reader(principal)
        with self._reading() as db:
            case = self._case(db, brain_id, case_set_id, case_id)
            answer = json.loads(self.blobs.read(brain_id, case['answer_hash']))
            return {'id': case_id, 'answer': answer, 'evaluator_refs': case['evaluator_refs']}

    @staticmethod
    def _exposure_forbidden(db, brain_id, token) -> bool:
        """True when this fingerprint belongs to a qualification family whose exam is still
        ahead (reserved or not yet consumed)."""
        held_out = db.execute(
            'SELECT 1 FROM improvement_case_families WHERE brain_id=? '
            "AND fingerprint=? AND split='qualification' LIMIT 1",
            (brain_id, token),
        ).fetchone()
        claim = db.execute(
            'SELECT q.status FROM improvement_qualification_claims c JOIN improvement_qualification q '
            'ON q.id=c.reservation_id AND q.brain_id=c.brain_id WHERE c.brain_id=? AND c.fingerprint=?',
            (brain_id, token),
        ).fetchone()
        return bool(held_out) and (not claim or claim['status'] != 'consumed')

    def improver_cases(self, principal, case_set_id):
        """The tuning cases the improver may study. Handing them out marks their fingerprints as
        exposed, which bars those families from any later qualification."""
        brain_id = self._reader(principal)
        with self._writing() as db:
            self._enabled(db, brain_id)
            self._row(db, 'improvement_case_sets', brain_id, case_set_id)
            tuning = [
                json.loads(found[0])
                for found in db.execute(
                    'SELECT case_json FROM improvement_cases WHERE case_set_id=? AND brain_id=? '
                    "AND split='tuning' ORDER BY id",
                    (case_set_id, brain_id),
                )
            ]
            for case in tuning:
                if any(
                    self._exposure_forbidden(db, brain_id, token) for token in case['fingerprints']
                ):
                    raise IM.ConflictError('qualification_exposure_denied')
            handed_out = [self._solver(db, brain_id, case) for case in tuning]
            for case in tuning:
                for token in case['fingerprints']:
                    db.execute(
                        'INSERT OR IGNORE INTO improvement_case_exposures VALUES(?,?,?,?)',
                        (brain_id, token, case_set_id, time.time()),
                    )
            return handed_out

    # ---------- qualification: reserve once, consume once ----------

    @classmethod
    def _owner_pins(cls, principal, pins):
        """(the brain, a frozen and shape-checked copy of the pins)."""
        brain_id = IM._brain(principal)
        frozen = _frozen(pins)
        cls._pin_shape(frozen)
        return brain_id, frozen

    @staticmethod
    def _pin_shape(pin_set):
        _fields(pin_set, _PIN_KEYS)
        _text(pin_set['experiment_id'], 128)
        version = pin_set['policy_version']
        if type(version) is not int or version < 0:
            raise ValueError('invalid_trial_policy_pin')
        for key in _PIN_KEYS - {'experiment_id', 'policy_version'}:
            _digest(pin_set[key])

    @staticmethod
    def _reservation(record):
        keys = ('case_set_id', 'pins_hash', 'status')
        return {'reservation_id': record['id'], **{key: record[key] for key in keys}}

    def reserve_qualification(self, principal, case_set_id, pins, *, event_key):
        _brain, pins = self._owner_pins(principal, pins)
        IM.ensure(self.store)
        with self._writing() as db:
            return self._reserve_qualification_in(
                db, principal, case_set_id, pins, event_key=event_key
            )

    @staticmethod
    def _pinned_records_exist(db, brain_id, pins) -> bool:
        """The pinned contract and both bundles are stored for this brain."""
        wanted = [('improvement_contracts', pins['contract_hash'])]
        wanted += [
            ('improvement_bundles', pins[key])
            for key in ('base_bundle_hash', 'candidate_bundle_hash')
        ]
        for table, manifest_hash in wanted:
            hit = db.execute(
                f'SELECT 1 FROM {table} WHERE brain_id=? AND manifest_hash=?',
                (brain_id, manifest_hash),
            ).fetchone()
            if not hit:
                return False
        return True

    @staticmethod
    def _fingerprint_taken(db, brain_id, token) -> bool:
        """Already claimed by another reservation, or already shown to an improver."""
        for table in ('improvement_qualification_claims', 'improvement_case_exposures'):
            hit = db.execute(
                f'SELECT 1 FROM {table} WHERE brain_id=? AND fingerprint=?', (brain_id, token)
            ).fetchone()
            if hit:
                return True
        return False

    def _create_reservation(self, db, brain_id, case_set_id, pins):
        if not self._pinned_records_exist(db, brain_id, pins):
            raise PermissionError(_UNAVAILABLE)
        claimed = {
            found[0]
            for found in db.execute(
                'SELECT fingerprint FROM improvement_case_families WHERE case_set_id=? '
                "AND brain_id=? AND split='qualification'",
                (case_set_id, brain_id),
            )
        }
        if not claimed:
            raise ValueError('qualification_cases_required')
        if any(self._fingerprint_taken(db, brain_id, token) for token in claimed):
            raise IM.ConflictError('qualification_family_unavailable')
        # Every source behind the exam must still be read under the grant that was pinned.
        sources = db.execute(
            'SELECT DISTINCT s.manifest_json FROM improvement_case_sources c JOIN improvement_snapshots s '
            'ON s.id=c.snapshot_id AND s.brain_id=c.brain_id WHERE c.case_set_id=? AND c.brain_id=?',
            (case_set_id, brain_id),
        )
        for found in sources:
            if json.loads(found[0])['grant_hash'] != pins['grant_hash']:
                raise IM.ConflictError('stale_source_grant')
        reservation_id = 'iq_' + secrets.token_hex(12)
        db.execute(
            'INSERT INTO improvement_qualification VALUES(?,?,?,?,?,?,?,?)',
            (
                reservation_id,
                brain_id,
                case_set_id,
                IM._hash(pins),
                IM._json(pins),
                'reserved',
                time.time(),
                None,
            ),
        )
        for token in claimed:
            db.execute(
                'INSERT INTO improvement_qualification_claims VALUES(?,?,?)',
                (brain_id, token, reservation_id),
            )
        return self._row(db, 'improvement_qualification', brain_id, reservation_id)

    def _reserve_qualification_in(self, db, principal, case_set_id, pins, *, event_key):
        self._own_transaction(db)
        brain_id, pins = self._owner_pins(principal, pins)
        payload = {'case_set_id': case_set_id, 'pins': pins}
        earlier = IM.ImprovementStore._replay(
            db, brain_id, event_key, 'qualification_reserve', payload
        )
        if earlier is not None:
            return earlier
        from improvement_experiment_qualification import require_legacy_qualification

        require_legacy_qualification(db, brain_id, case_set_id, pins)
        self._enabled(db, brain_id)
        case_set = self._row(db, 'improvement_case_sets', brain_id, case_set_id)
        policy = IM.ImprovementStore._policy(db, brain_id)
        stale = (
            case_set['manifest_hash'] != pins['case_set_hash']
            or policy['version'] != pins['policy_version']
        )
        if stale:
            raise IM.ConflictError('stale_qualification_pin')
        reservation = db.execute(
            'SELECT * FROM improvement_qualification WHERE brain_id=? AND case_set_id=?',
            (brain_id, case_set_id),
        ).fetchone()
        if reservation is None:
            reservation = self._create_reservation(db, brain_id, case_set_id, pins)
        elif reservation['pins_hash'] != IM._hash(pins):
            raise IM.ConflictError('qualification_already_reserved')
        outcome = self._reservation(reservation)
        self._event(db, principal, event_key, 'qualification_reserve', payload, outcome)
        return outcome

    def consume_qualification(self, principal, reservation_id, pins, *, event_key):
        brain_id, pins = self._owner_pins(principal, pins)
        self._require_readable()
        payload = {'reservation_id': reservation_id, 'pins': pins}
        with self._writing() as db:
            earlier = IM.ImprovementStore._replay(
                db, brain_id, event_key, 'qualification_consume', payload
            )
            if earlier is not None:
                return earlier
            reservation = self._row(db, 'improvement_qualification', brain_id, reservation_id)
            from improvement_experiment_qualification import require_legacy_qualification

            require_legacy_qualification(db, brain_id, reservation['case_set_id'], pins)
            if reservation['pins_hash'] != IM._hash(pins):
                raise IM.ConflictError('stale_qualification_pin')
            # Consuming twice is harmless: the second call only reports the same state.
            if reservation['status'] == 'reserved':
                db.execute(
                    "UPDATE improvement_qualification SET status='consumed',consumed_at=? WHERE id=?",
                    (time.time(), reservation_id),
                )
            outcome = dict(self._reservation(reservation), status='consumed')
            self._event(db, principal, event_key, 'qualification_consume', payload, outcome)
            return outcome
