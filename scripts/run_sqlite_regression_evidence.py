"""Run CI-safe tests from a clean revision and publish live regression evidence."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest


def git(worktree: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(worktree), *args], capture_output=True,
                          text=True, encoding="utf-8", check=True).stdout.strip()


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Evidence:
    def __init__(self, worktree: Path, commit: str, output: Path, *, targeted: bool):
        self.worktree = worktree
        self.output = output
        self.summary = {"contract": "ACTION_SQLITE_REGRESSION_EVIDENCE_V1", "worktree": str(worktree),
                        "commit": commit, "scope": "TARGETED" if targeted else "CI_SAFE",
                        "started_at": now(), "platform": os.name, "status": "RUNNING",
                        "collected": None, "passed": 0, "skipped": 0, "failures": [], "errors": []}

    def publish(self) -> None:
        temporary = self.output.with_name(f".report-{uuid.uuid4().hex[:12]}.tmp")
        try:
            temporary.write_text(json.dumps(self.summary, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(temporary, self.output)
        finally:
            temporary.unlink(missing_ok=True)

    def pytest_collection_finish(self, session):
        self.summary["collected"] = len(session.items)
        self.publish()

    def pytest_collectreport(self, report):
        if report.failed:
            self.summary["errors"].append({"test": report.nodeid, "phase": "collection",
                                           "detail": report.longreprtext, "captured": list(report.sections)})
            self.publish()

    def pytest_runtest_logreport(self, report):
        if report.passed and report.when == "call":
            self.summary["passed"] += 1
        if report.skipped:
            self.summary["skipped"] += 1
        if report.failed:
            key = "failures" if report.when == "call" else "errors"
            self.summary[key].append({"test": report.nodeid, "phase": report.when,
                                      "detail": report.longreprtext, "captured": list(report.sections)})
            self.publish()
        elif report.when == "teardown" and (self.summary["passed"] + self.summary["skipped"]) % 25 == 0:
            self.publish()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worktree", type=Path, required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--basetemp", type=Path, required=True)
    parser.add_argument("--test", action="append", default=[])
    args = parser.parse_args()
    worktree = args.worktree.resolve(strict=True)
    head = git(worktree, "rev-parse", "HEAD")
    expected = git(worktree, "rev-parse", args.expected_commit + "^{commit}")
    if head != expected or git(worktree, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("REGRESSION_REQUIRES_CLEAN_EXPECTED_COMMIT")
    # Validate a never-used scratch path to prevent pytest from clearing unrelated data.
    output = args.report.resolve()
    scratch = args.basetemp.resolve()
    if output.is_relative_to(worktree) or scratch.is_relative_to(worktree) or output.is_relative_to(scratch):
        raise ValueError("REGRESSION_OUTPUT_MUST_BE_OUTSIDE_CHECKOUT_AND_SCRATCH")
    if output.exists() or scratch.exists():
        raise FileExistsError("REGRESSION_OUTPUT_OR_SCRATCH_ALREADY_EXISTS")

    names = args.test or [line.strip() for line in (worktree / "tests/ci_safe_tests.txt")
                          .read_text(encoding="utf-8").splitlines()
                          if line.strip() and not line.lstrip().startswith("#")]
    output.parent.mkdir(parents=True, exist_ok=True)
    evidence = Evidence(worktree, head, output, targeted=bool(args.test))
    evidence.publish()
    import sys

    source = str(worktree / "src")
    sys.path.insert(0, source)
    # Child interpreters need the same pinned sources as the pytest parent.
    os.environ["PYTHONPATH"] = source
    os.environ["CI"] = "true"
    os.chdir(worktree)
    result = pytest.main(["-q", "--basetemp", str(scratch), *names], plugins=[evidence])
    unchanged = git(worktree, "rev-parse", "HEAD") == head and not git(
        worktree, "status", "--porcelain", "--untracked-files=normal",
    )
    evidence.summary.update(finished_at=now(), exit_code=int(result),
                            status=("PASS" if result == 0 else "FAILED") if unchanged else "INVALID_CHANGED_SOURCE")
    evidence.publish()
    return int(result) if unchanged else 2


if __name__ == "__main__":
    raise SystemExit(main())
