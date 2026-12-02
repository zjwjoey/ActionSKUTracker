import pytest

from action_tracker.operations.backup_sets import write_immutable
from action_tracker.operations.storage_lifecycle import create_candidate
from action_tracker.operations.storage_v5_epoch import RecoveryError
from action_tracker.operations.storage_v52_readiness import inspect_cutover_evidence


def test_cutover_evidence_missing_does_not_change_candidate_files(tmp_path):
    scope = tmp_path / "isolated"
    create_candidate(scope, protected_roots=[])
    before = {item.name for item in scope.iterdir()}
    result = inspect_cutover_evidence(scope)
    assert result["status"] == "BLOCKED"
    assert "PRESSURE_MATRIX_INCOMPLETE" in result["defects"]
    assert result["production_cutover_authorized"] is False
    assert {item.name for item in scope.iterdir()} == before


def test_cutover_evidence_rejects_duplicate_transactions(tmp_path):
    scope = tmp_path / "isolated"
    create_candidate(scope, protected_roots=[])
    prior = {"epoch_id": "old", "sequence": 20, "database_id": "candidate"}
    successor = {"epoch_id": "new", "sequence": 0, "database_id": "candidate"}
    write_immutable(scope / "cycle-01.json", {"cycle": 1, "previous": prior, "active": successor})
    for number in (1, 2):
        head = {**prior, "sequence": number, "tx_id": "same-transaction"}
        write_immutable(scope / f"commit-01-{number:02d}.json", {"head": head})
    with pytest.raises(RecoveryError, match="DUPLICATE_OR_UNBOUND"):
        inspect_cutover_evidence(scope)
