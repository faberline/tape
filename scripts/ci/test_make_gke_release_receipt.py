#!/usr/bin/env python3
"""Tests for scripts/make-gke-release-receipt.py.

The tests run the real script on suite results built in a temporary
directory. They do not mock the script.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "make-gke-release-receipt.py"
CONTRACT = ROOT / "scripts" / "verify-release-contract.py"
FIXTURES = ROOT / "scripts" / "ci" / "fixtures" / "gke-suite-results"
SUITES = ("operator_recovery", "operator_ha", "operator_restore", "operator_upgrade")

CANDIDATE: dict[str, Any] = {
    "schema": "cclab.tape.candidate-manifest.v1",
    "repository": "faberline/tape",
    "workflow_path": ".github/workflows/tape-release-candidate.yml",
    "workflow_id": 1,
    "run_id": "123456789",
    "run_attempt": "1",
    "run_url": "https://github.com/faberline/tape/actions/runs/123456789",
    "source_ref": "refs/heads/main",
    "workflow_ref": "faberline/tape/.github/workflows/tape-release-candidate.yml@refs/heads/main",
    "commit": "a" * 40,
    "version": "0.6.0",
    "tag": "tape@0.6.0",
    "candidate_tag": "release-candidate-123456789-1",
    "pr": None,
    "image": {
        "repository": "ghcr.io/faberline/tape",
        "root_digest": "sha256:" + "1" * 64,
        "amd64_digest": "sha256:" + "2" * 64,
        "arm64_digest": "sha256:" + "3" * 64,
    },
    "artifacts": {},
    "sboms": {},
    "jobs": {
        name: "success"
        for name in (
            "identity",
            "build",
            "tape-release-gates",
            "manifest",
            "ghcr-image-and-attest",
            "verify-candidate",
            "verify-libraries",
            "test-client",
            "gke-e2e",
            "image-arm64",
            "result",
        )
    },
}


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def load_contract() -> Any:
    spec = importlib.util.spec_from_file_location("verify_release_contract", CONTRACT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MakeGkeReceiptTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="tape-gke-receipt-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.candidate = self.root / "candidate" / "final-candidate-manifest.json"
        self.candidate.parent.mkdir()
        self.candidate.write_text(json.dumps(CANDIDATE, sort_keys=True) + "\n")
        self.suites = self.root / "suites"
        self.suites.mkdir()
        for name in SUITES:
            shutil.copy2(FIXTURES / f"{name}.json", self.suites / f"{name}.json")
        self.out_dir = self.root / "out"
        self.output = self.out_dir / "tape-gke-receipt.json"
        self.sidecar = self.out_dir / "tape-gke-receipt.json.sha256"

    def run_maker(self, suite_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--candidate-manifest",
                str(self.candidate),
                "--suite-results",
                str(suite_dir or self.suites),
                "--output",
                str(self.output),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def edit_suite(self, name: str, change: Any) -> None:
        path = self.suites / f"{name}.json"
        value = json.loads(path.read_text())
        change(value)
        path.write_text(json.dumps(value, sort_keys=True) + "\n")

    def assert_refused_and_empty(self, result: subprocess.CompletedProcess[str], reason: str) -> None:
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("GKE receipt refused:", result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertFalse(self.output.exists(), "a refused run must not write the receipt")
        self.assertFalse(self.sidecar.exists(), "a refused run must not write the sidecar")

    def test_builds_receipt_that_the_verifier_accepts(self) -> None:
        result = self.run_maker()
        self.assertEqual(result.returncode, 0, result.stderr)

        raw = self.output.read_bytes()
        receipt = json.loads(raw)
        self.assertEqual(receipt["schema"], "tape.gke-release-receipt/v2")
        self.assertEqual(receipt["result"], "passed")
        self.assertIs(receipt["complete"], True)
        self.assertEqual(set(receipt["gke"]), {"functional", "image", "image_provenance"})
        self.assertEqual(len(receipt["gke"]["functional"]), 12)
        self.assertTrue(all(value == "passed" for value in receipt["gke"]["functional"].values()))
        for name in SUITES:
            self.assertEqual(
                receipt["evidence"][f"{name}_sha256"],
                sha256((FIXTURES / f"{name}.json").read_bytes()),
            )
        self.assertEqual(
            self.sidecar.read_text(),
            f"{sha256(raw)}  tape-gke-receipt.json\n",
        )

        contract = load_contract()
        fixture = Path(tempfile.mkdtemp(prefix="tape-gke-verify-", dir=self.root))
        commit = contract.build_fixture(fixture)
        verify = subprocess.run(
            contract.fixture_command(
                fixture,
                commit=commit,
                attempt="3",
                receipt=fixture / "tape-gke-receipt.json",
                sidecar=fixture / "tape-gke-receipt.json.sha256",
            ),
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(verify.returncode, 0, verify.stderr or verify.stdout)

    def test_missing_suite_file_refuses_and_writes_nothing(self) -> None:
        (self.suites / "operator_ha.json").unlink()
        result = self.run_maker()
        self.assert_refused_and_empty(result, "operator_ha")

    def test_failed_suite_refuses_and_writes_nothing(self) -> None:
        self.edit_suite("operator_restore", lambda value: value.update(ok=False))
        result = self.run_maker()
        self.assert_refused_and_empty(result, "operator_restore")

    def test_missing_field_refuses_and_writes_nothing(self) -> None:
        def drop_failover(value: dict[str, Any]) -> None:
            value["steps"] = [s for s in value["steps"] if s.get("receipt_field") != "raft_failover"]

        self.edit_suite("operator_ha", drop_failover)
        result = self.run_maker()
        self.assert_refused_and_empty(result, "raft_failover")

    def test_duplicated_field_refuses_and_writes_nothing(self) -> None:
        self.edit_suite(
            "operator_recovery",
            lambda value: value["steps"].append({"step": "duplicate", "receipt_field": "gcs_backup"}),
        )
        result = self.run_maker()
        self.assert_refused_and_empty(result, "gcs_backup")

    def test_wrong_suite_name_refuses_and_writes_nothing(self) -> None:
        self.edit_suite("operator_upgrade", lambda value: value.update(suite="operator_ha"))
        result = self.run_maker()
        self.assert_refused_and_empty(result, "operator_upgrade")

    def test_receipt_names_no_cloud_identity(self) -> None:
        result = self.run_maker()
        self.assertEqual(result.returncode, 0, result.stderr)
        raw = self.output.read_text()
        receipt = json.loads(raw)
        scoped = json.dumps({"gke": receipt["gke"], "evidence": receipt["evidence"]}, sort_keys=True)
        # The candidate block keeps its own run_id key, so the scoped text omits it.
        for forbidden in ("gs://", "axiom-502607", "asia-east1", "project", "cluster", "bucket", "run_id", "cleanup"):
            self.assertNotIn(forbidden, scoped)
        for forbidden in ("gs://", "axiom-502607", "asia-east1"):
            self.assertNotIn(forbidden, raw)
        self.assertIsNone(
            re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}", raw),
            "the receipt must hold no e-mail address",
        )


if __name__ == "__main__":
    unittest.main()
