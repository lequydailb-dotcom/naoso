"""Siêu dữ liệu biên nhận ngữ nghĩa ở dạng nguội; dựng đối tượng không chụp, không di trú, không dò gì."""

import json
from contextlib import closing

import improvement_store as IM
from improvement_candidate_records import CandidateRecords, identifier
from improvement_trial_records import _brain

# Các cột của biên nhận được đưa ra ngoài nguyên tên, sau receipt_id.
_PUBLIC_COLUMNS = (
    'candidate_id',
    'experiment_id',
    'operation_id',
    'result_id',
    'binding_hash',
    'assessment_hash',
    'blob_hash',
    'created_at',
)
_BY_CANDIDATE = (
    'SELECT * FROM improvement_semantic_receipts WHERE candidate_id=? AND brain_id=? '
    'ORDER BY created_at,id'
)
# Biên nhận ngữ nghĩa có từ schema version 6.
_FIRST_VERSION = 6


class SemanticReceipts:
    def __init__(self, assets):
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_semantic_store_required')
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs

    @staticmethod
    def _scope(principal, candidate_id):
        """Bộ não của người gọi, sau khi kiểm id ứng viên hợp lệ."""
        scoped = _brain(principal)
        identifier(candidate_id)
        return scoped

    def _connect(self):
        return closing(self.store._conn())

    @staticmethod
    def public(row):
        shown = {'receipt_id': row['id']}
        shown.update((column, row[column]) for column in _PUBLIC_COLUMNS)
        return shown

    def row(self, connection, principal, candidate_id, receipt_id=None):
        brain = self._scope(principal, candidate_id)
        CandidateRecords._row(connection, brain, candidate_id)
        matches = connection.execute(_BY_CANDIDATE, (candidate_id, brain)).fetchall()
        if receipt_id is not None:
            identifier(receipt_id)
            matches = [entry for entry in matches if entry['id'] == receipt_id]
        if len(matches) == 1:
            return matches[0]
        raise PermissionError('semantic_receipt_unavailable')

    def history(self, principal, candidate_id):
        brain = self._scope(principal, candidate_id)
        if IM._schema_version(self.store) < _FIRST_VERSION:
            return []
        with self._connect() as connection:
            CandidateRecords._row(connection, brain, candidate_id)
            receipts = connection.execute(_BY_CANDIDATE, (candidate_id, brain)).fetchall()
            return [self.public(entry) for entry in receipts]

    def _load(self, principal, blob_hash):
        return json.loads(self.blobs.read(_brain(principal), blob_hash))

    def read(self, principal, candidate_id, receipt_id=None):
        with self._connect() as connection:
            stored = self.row(connection, principal, candidate_id, receipt_id)
        value = self._load(principal, stored['blob_hash'])
        binding = self._load(principal, stored['binding_blob_hash'])
        # Mọi điều kiện phải cùng đúng thì biên nhận mới còn nguyên như lúc ghi.
        intact = (
            IM._hash(value) == stored['blob_hash']
            and IM._hash(binding) == stored['binding_hash']
            and value.get('binding') == binding
            and IM._hash(value.get('assessment')) == stored['assessment_hash']
            and value.get('candidate_id') == candidate_id
            and value.get('operation_id') == stored['operation_id']
            and value.get('result_id') == stored['result_id']
        )
        if not intact:
            raise IM.ConflictError('semantic_receipt_changed')
        return self.public(stored), value
