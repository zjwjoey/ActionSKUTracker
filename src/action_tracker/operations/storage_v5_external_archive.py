"""Independent repository admission for explicitly paired isolated workspaces."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .backup_sets import read_json, safe_path
from .storage_lifecycle import require_candidate
from .storage_v5_capacity import Budget
from .storage_v5_epoch import RecoveryError


IN_FLIGHT = 128 * 1024**2
REPOSITORY_OVERHEAD = 64 * 1024**2


class ArchiveBudget(Budget):
    """A separate ceiling for long-term data, never used as the local budget."""

    maximum = 2**63 - 1


@dataclass(frozen=True)
class ExternalArchive:
    local_scope: Path
    scope: Path
    repository: Path
    repository_id: str
    owner_token: str
    limit_bytes: int

    def verify(self, local_scope: Path, repository: Path, repository_id: str):
        scope = require_candidate(safe_path(self.scope, file=False))
        marker = read_json(safe_path(scope / ".storage_candidate.json"))
        path = safe_path(repository, file=False)
        if (local_scope != self.local_scope or scope.is_relative_to(local_scope)
                or local_scope.is_relative_to(scope)
                or path != self.repository or path.parent != scope or not path.is_dir()
                or repository_id != self.repository_id or marker.get("owner_token") != self.owner_token):
            raise RecoveryError("V5_EXTERNAL_ARCHIVE_BINDING_MISMATCH")
        return ArchiveBudget(scope, limit=self.limit_bytes)

    @contextmanager
    def admit_snapshot(self, backend, source_bytes: int, upload_limit_bytes: int):
        budget = self.verify(self.local_scope, Path(backend.config.repository_path),
                             backend.config.expected_repository_id)
        with admit_repository_snapshot(budget, backend, source_bytes, upload_limit_bytes):
            yield


@contextmanager
def admit_repository_snapshot(budget, backend, source_bytes, upload_limit_bytes):
    """Charge upload growth to the repository's own volume and budget."""
    reserve = min(source_bytes, upload_limit_bytes) + REPOSITORY_OVERHEAD + IN_FLIGHT
    previous = backend.snapshot_capacity_probe
    with budget.admit(peak=reserve, final=reserve) as lease:
        def check():
            if previous is not None:
                previous()
            lease.check(additional=IN_FLIGHT)

        check()
        backend.snapshot_capacity_probe = check
        try:
            yield
        finally:
            backend.snapshot_capacity_probe = previous


def configured_external_archive(epoch, archive, repository: Path):
    scope, token, limit = (archive.get(key) for key in (
        "external_scope", "external_owner_token", "external_limit_bytes",
    ))
    if all(value is None for value in (scope, token, limit)):
        return None
    if (not isinstance(scope, str) or not Path(scope).is_absolute()
            or not isinstance(token, str) or not token
            or type(limit) is not int or not 0 < limit <= ArchiveBudget.maximum):
        raise RecoveryError("V5_EXTERNAL_ARCHIVE_SETTINGS_INVALID")
    pair = ExternalArchive(epoch.scratch, safe_path(Path(scope), file=False), repository,
                           archive["repository_id"], token, limit)
    pair.verify(epoch.scratch, repository, archive["repository_id"])
    return pair
