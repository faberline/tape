#!/usr/bin/env python3
"""Tests for scripts/make-gke-run-evidence.py.

The tests run the real scripts on fixture inputs. They do not mock
validate_candidate.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_SCRIPT = ROOT / "scripts" / "make-gke-run-evidence.py"
RECEIPT_SCRIPT = ROOT / "scripts" / "make-gke-release-receipt.py"

TAPE_PASSED = {
    "operator_reconcile_1x1": "passed",
    "append_replay_lifecycle": "passed",
    "subscription_pull_ack_cursor": "passed",
    "subscription_lag_gauge": "passed",
    "pod_restart_data_retention": "passed",
    "gcs_backup": "passed",
    "cold_restore_from_backup": "passed",
    "bootstrap_seed_uri_restart": "passed",
    "seed_cleared_rolling_restart_retention": "passed",
    "post_failover_write_committed": "passed",
}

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

ACCEPTANCE: dict[str, Any] = {
    "schema": "axiom.gcp.operator.acceptance.v1",
    "project_id": "fixture-gke-project",
    "region": "asia-east1",
    "run_id": "tapeacc01",
    "backup_bucket": "fixture-bucket",
    "acceptance": {
        "tape": {
            "schema": "axiom.gcp.tape.acceptance.v1",
            **TAPE_PASSED,
            "gcs_object": "tape/tapeacc01-1.tar",
            "gcs_object_bytes": 1024,
            "topology_1_to_3": {"from": 1, "to": 3, "ready_pods": 3},
            "raft_failover": {
                "leader_before": "tape-0",
                "leader_after": "tape-1",
                "leader_pod_uid_before": "uid-a",
                "leader_pod_uid_after": "uid-b",
                "distinct": True,
                "term_before": 1,
                "term_after": 2,
                "leader_pod_replaced": "passed",
            },
        }
    },
}

ZONE = "asia-east1-b"


def write_json(path: Path, value: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")
    return path


def run_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
    )


class MakeGkeRunEvidenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.candidate = write_json(
            self.tmp / "candidate" / "final-candidate-manifest.json", CANDIDATE
        )
        self.acceptance = write_json(
            self.tmp / "evidence" / "acceptance.json", ACCEPTANCE
        )
        self.output = self.tmp / "evidence"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def evidence_args(self, zone: str = ZONE, cleanup: str = "clean") -> list[str]:
        return [
            "--candidate-manifest",
            str(self.candidate),
            "--acceptance",
            str(self.acceptance),
            "--zone",
            zone,
            "--cleanup-status",
            cleanup,
            "--output-dir",
            str(self.output),
        ]

    def assert_no_evidence_written(self) -> None:
        for name in ("run.json", "images.json", "cleanup.json"):
            self.assertFalse((self.output / name).exists(), name)

    def test_makes_three_files_that_the_receipt_script_accepts(self) -> None:
        result = run_script(EVIDENCE_SCRIPT, *self.evidence_args())
        self.assertEqual(result.returncode, 0, result.stderr)

        run = json.loads((self.output / "run.json").read_text())
        self.assertEqual(
            run,
            {
                "schema": "axiom.gcp.operator.run.v1",
                "run_id": "tapeacc01",
                "project_id": "fixture-gke-project",
                "region": "asia-east1",
                "gke_zone": ZONE,
                "git_sha": "a" * 12,
                "git_dirty": False,
                "image_provenance": "prebuilt",
            },
        )
        images = json.loads((self.output / "images.json").read_text())
        self.assertEqual(images, {"tape": "ghcr.io/faberline/tape@sha256:" + "1" * 64})
        cleanup = json.loads((self.output / "cleanup.json").read_text())
        self.assertEqual(cleanup["status"], "clean")
        self.assertEqual(
            cleanup["preserved"],
            {"artifact_registry": True, "preexisting_apis": True},
        )

        receipt_dir = self.tmp / "receipt"
        receipt = run_script(
            RECEIPT_SCRIPT,
            "--candidate-manifest",
            str(self.candidate),
            "--run",
            str(self.output / "run.json"),
            "--images",
            str(self.output / "images.json"),
            "--acceptance",
            str(self.acceptance),
            "--cleanup",
            str(self.output / "cleanup.json"),
            "--output",
            str(receipt_dir / "tape-gke-receipt.json"),
        )
        self.assertEqual(receipt.returncode, 0, receipt.stderr)

        data = json.loads((receipt_dir / "tape-gke-receipt.json").read_text())
        self.assertEqual(data["result"], "passed")
        self.assertEqual(data["gke"]["run_id"], "tapeacc01")
        sidecar = (receipt_dir / "tape-gke-receipt.json.sha256").read_text()
        self.assertTrue(sidecar.endswith("  tape-gke-receipt.json\n"), sidecar)

    def test_refuses_cleanup_status_other_than_clean(self) -> None:
        result = run_script(EVIDENCE_SCRIPT, *self.evidence_args(cleanup="dirty"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GKE evidence refused: cleanup status must be clean", result.stderr)
        self.assert_no_evidence_written()

    def test_refuses_zone_of_another_region(self) -> None:
        result = run_script(EVIDENCE_SCRIPT, *self.evidence_args(zone="europe-west1-b"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("zone does not belong to the run region", result.stderr)
        self.assert_no_evidence_written()

    def test_refuses_candidate_with_a_failed_job(self) -> None:
        candidate = copy.deepcopy(CANDIDATE)
        candidate["jobs"]["gke-e2e"] = "failure"
        self.candidate = write_json(self.tmp / "failed" / "final-candidate-manifest.json", candidate)
        result = run_script(EVIDENCE_SCRIPT, *self.evidence_args())
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "GKE receipt refused: candidate does not bind every required successful job",
            result.stderr,
        )
        self.assert_no_evidence_written()

    def test_receipt_script_refuses_a_swapped_image(self) -> None:
        result = run_script(EVIDENCE_SCRIPT, *self.evidence_args())
        self.assertEqual(result.returncode, 0, result.stderr)
        write_json(
            self.output / "images.json",
            {"tape": "ghcr.io/faberline/tape@sha256:" + "9" * 64},
        )
        receipt = run_script(
            RECEIPT_SCRIPT,
            "--candidate-manifest",
            str(self.candidate),
            "--run",
            str(self.output / "run.json"),
            "--images",
            str(self.output / "images.json"),
            "--acceptance",
            str(self.acceptance),
            "--cleanup",
            str(self.output / "cleanup.json"),
            "--output",
            str(self.tmp / "receipt" / "tape-gke-receipt.json"),
        )
        self.assertNotEqual(receipt.returncode, 0)
        self.assertIn("GKE runtime image is not the candidate root digest", receipt.stderr)


if __name__ == "__main__":
    unittest.main()
