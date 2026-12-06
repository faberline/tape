#!/usr/bin/env python3
"""Tests for scripts/make-gke-suite-result.py.

The tests run the real script on evidence folders built in a temporary
directory. They do not mock the script.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "make-gke-suite-result.py"
FIXTURES = ROOT / "scripts" / "ci" / "fixtures" / "gke-suite-results"
SCHEMA = "tape.gke-suite-result/v1"
SUITES = ("operator_recovery", "operator_ha", "operator_restore", "operator_upgrade")
PREFIX = "[pod/tape-e2e-abc/test] 2026-12-06T10:00:00.000000000Z "


def load_script() -> Any:
    spec = importlib.util.spec_from_file_location("make_gke_suite_result", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_folder(
    root: Path,
    lines: list[str],
    *,
    status: bool = True,
    write_status: bool = True,
    log_name: str = "logs-test-pod.txt",
) -> Path:
    folder = root / "evidence"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / log_name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    if write_status:
        state = "succeeded: 1" if status else "failed: 1"
        (folder / "test-job-status.yaml").write_text(
            f"status:\n  {state}\n", encoding="utf-8"
        )
    return folder


def evidence_line(
    suite: str,
    step: str,
    field: str | None = None,
    ok: bool = True,
    **detail: Any,
) -> str:
    body: dict[str, Any] = {"suite": suite, "step": step, "ok": ok}
    if field is not None:
        body["receipt_field"] = field
    body.update(detail)
    return PREFIX + "E2E_EVIDENCE " + json.dumps(body)


def run(folder: Path, suite: str, out: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--evidence-dir",
            str(folder),
            "--suite",
            suite,
            "--output",
            str(out),
        ],
        capture_output=True,
        text=True,
    )


class MakeGkeSuiteResultTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.out = self.tmp / "out" / "operator_ha.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def fresh_root(self) -> Path:
        return Path(tempfile.mkdtemp(dir=self.tmp))

    def test_builds_the_result_from_a_good_folder(self) -> None:
        folder = make_folder(
            self.tmp,
            [
                evidence_line(
                    "operator_ha",
                    "scaled tape to 3 replicas",
                    "topology_1_to_3",
                    replicas=3,
                ),
                evidence_line(
                    "operator_ha",
                    "survivor became raft leader",
                    "raft_failover",
                    leader="tape-1",
                ),
                "kubectl: a line without the marker",
            ],
        )
        done = run(folder, "operator_ha", self.out)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            json.loads(self.out.read_text(encoding="utf-8")),
            {
                "schema": SCHEMA,
                "suite": "operator_ha",
                "ok": True,
                "steps": [
                    {
                        "step": "scaled tape to 3 replicas",
                        "receipt_field": "topology_1_to_3",
                    },
                    {
                        "step": "survivor became raft leader",
                        "receipt_field": "raft_failover",
                    },
                ],
            },
        )

    def test_a_detail_key_is_not_copied(self) -> None:
        folder = make_folder(
            self.tmp,
            [
                evidence_line(
                    "operator_ha",
                    "scaled tape to 3 replicas",
                    "topology_1_to_3",
                    bucket="secret-bucket",
                    seed="gs://secret-bucket/key",
                )
            ],
        )
        done = run(folder, "operator_ha", self.out)
        self.assertEqual(done.returncode, 0, done.stderr)
        text = self.out.read_text(encoding="utf-8")
        for leaked in ("bucket", "secret-bucket", '"seed"', "gs://"):
            self.assertNotIn(leaked, text)

    def test_a_previous_log_is_not_read(self) -> None:
        folder = make_folder(
            self.tmp,
            [evidence_line("operator_ha", "scaled tape to 3 replicas", "topology_1_to_3")],
            log_name="logs-test-pod-previous.txt",
        )
        done = run(folder, "operator_ha", self.out)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("GKE suite result refused: no log file", done.stderr)
        self.assertFalse(self.out.exists())

    def test_refusals_write_nothing(self) -> None:
        good = evidence_line("operator_ha", "scaled tape to 3 replicas", "topology_1_to_3")
        cases: list[tuple[str, list[str], dict[str, Any], str]] = [
            ("no status file", [good], {"write_status": False}, "test-job-status.yaml is missing"),
            ("Job not succeeded", [good], {"status": False}, "the test Job did not succeed"),
            ("no E2E_EVIDENCE line", ["kubectl: nothing here"], {}, "no E2E_EVIDENCE line"),
            ("invalid JSON", [PREFIX + "E2E_EVIDENCE {not json"], {}, "invalid E2E_EVIDENCE line"),
            (
                "ok is false",
                [evidence_line("operator_ha", "s", "topology_1_to_3", ok=False)],
                {},
                "step s is not ok",
            ),
            (
                "wrong suite in a line",
                [evidence_line("operator_restore", "s", "topology_1_to_3")],
                {},
                "evidence line of suite operator_restore",
            ),
            (
                "unknown receipt field",
                [evidence_line("operator_ha", "s", "not_a_field")],
                {},
                "unknown receipt_field not_a_field",
            ),
            (
                "the same field twice",
                [
                    evidence_line("operator_ha", "a", "topology_1_to_3"),
                    evidence_line("operator_ha", "b", "topology_1_to_3"),
                ],
                {},
                "receipt_field topology_1_to_3 appears twice",
            ),
            (
                "no receipt field in operator_ha",
                [evidence_line("operator_ha", "s")],
                {},
                "no receipt_field step in operator_ha",
            ),
        ]
        for label, lines, kwargs, reason in cases:
            with self.subTest(label):
                out = self.fresh_root() / "out.json"
                folder = make_folder(self.fresh_root(), lines, **kwargs)
                done = run(folder, "operator_ha", out)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(f"GKE suite result refused: {reason}", done.stderr)
                self.assertFalse(out.exists())

        with self.subTest("evidence folder is missing"):
            out = self.fresh_root() / "out.json"
            done = run(self.tmp / "no-such-folder", "operator_ha", out)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("GKE suite result refused: evidence folder is missing", done.stderr)
            self.assertFalse(out.exists())

    def test_operator_upgrade_may_have_no_receipt_field(self) -> None:
        folder = make_folder(
            self.tmp,
            [evidence_line("operator_upgrade", "rolling upgrade keeps the events")],
        )
        out = self.tmp / "out" / "operator_upgrade.json"
        done = run(folder, "operator_upgrade", out)
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(out.read_text(encoding="utf-8"))
        self.assertIsNone(result["steps"][0]["receipt_field"])

    def test_the_committed_fixtures_are_valid(self) -> None:
        module = load_script()
        names: list[str] = []
        for suite in SUITES:
            with self.subTest(suite):
                data = json.loads((FIXTURES / f"{suite}.json").read_text(encoding="utf-8"))
                self.assertEqual(set(data), {"ok", "schema", "steps", "suite"})
                self.assertEqual(data["schema"], SCHEMA)
                self.assertEqual(data["suite"], suite)
                self.assertIs(data["ok"], True)
                names += [
                    step["receipt_field"]
                    for step in data["steps"]
                    if step["receipt_field"] is not None
                ]
        self.assertEqual(sorted(names), sorted(module.RECEIPT_FIELDS))

    def test_the_fixtures_name_no_private_item(self) -> None:
        for suite in SUITES:
            with self.subTest(suite):
                text = (FIXTURES / f"{suite}.json").read_text(encoding="utf-8")
                self.assertIsNone(
                    re.search(r"axiom-\d+|gs://|bucket|@|cluster|project", text, re.IGNORECASE)
                )


if __name__ == "__main__":
    unittest.main()
