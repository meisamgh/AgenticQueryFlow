"""Replay the same JOIN integration scenarios against actual Git revisions.

Run from the feature checkout with the project's Python environment. The
fixtures use real CrewAI, deterministic model scripts and disposable SQLite.
These are development regressions, not a held-out recovery accuracy estimate.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

CASES = (
    "repairs_required_join or investigates_join_grain"
)


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    with TemporaryDirectory(prefix="queryflow-comparison-") as directory:
        storage = Path(directory)
        for revision in ["33a75b7", "69cb1f8", "e84bf99", "working-tree"]:
            source = root / "src"
            if revision != "working-tree":
                checkout = storage / revision
                checkout.mkdir()
                archive = subprocess.check_output(
                    ["git", "archive", revision, "src"], cwd=root,
                )
                with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
                    bundle.extractall(checkout, filter="data")
                source = checkout / "src"
            result = subprocess.run(
                [sys.executable, "-m", "pytest", "-o", "addopts=", "-q",
                 "--disable-warnings", "--tb=short", "tests/test_hierarchical_crew.py",
                 "-k", CASES],
                cwd=root,
                env={**os.environ, "PYTHONPATH": str(source), "TEXT2SQL_TEST_REAL_CREW": "true",
                     "OTEL_SDK_DISABLED": "true", "CREWAI_TRACING_ENABLED": "false",
                     "CREWAI_STORAGE_DIR": str(storage / "crew")},
                check=False, capture_output=True, text=True,
            )
            print(json.dumps({"revision": revision, "exit_code": result.returncode,
                              "pytest_summary": result.stdout.splitlines()[-1:]}), flush=True)


if __name__ == "__main__":
    main()
