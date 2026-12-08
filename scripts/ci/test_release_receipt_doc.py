#!/usr/bin/env python3
"""Tests for docs/operations/release-receipt.md.

The tests read the real documentation and the real Rust test suites. They
check that the receipt table names the right suite and test for each field,
that the release steps are in order, and that the manual GCP tool is not a
release input. They do not mock anything.
"""

from __future__ import annotations

import importlib.util
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOC = ROOT / "docs" / "operations" / "release-receipt.md"
README = ROOT / "README.md"
STATUS = ROOT / "STATUS.md"
RECEIPT_SCRIPT = ROOT / "scripts" / "make-gke-release-receipt.py"
E2E_DIR = ROOT / "crates" / "tape" / "tests" / "it" / "e2e"

MANUAL_HEADING = "## Manual GCP acceptance (not a release input)"
GATE_LINE = "- Gate: `bash acceptance/gcp/scripts/verify-tape.sh`"

# The expected test of each receipt field: the test fn name in the suite.
EXPECTED_TEST = {
    "operator_reconcile_1x1": "replay_survives_the_serving_pod_replacement",
    "append_replay_lifecycle": "replay_survives_the_serving_pod_replacement",
    "pod_restart_data_retention": "replay_survives_the_serving_pod_replacement",
    "subscription_pull_ack_cursor": "replay_survives_the_serving_pod_replacement",
    "subscription_lag_gauge": "replay_survives_the_serving_pod_replacement",
    "gcs_backup": "backup_destroy_restore_brings_every_offset_back",
    "cold_restore_from_backup": "backup_destroy_restore_brings_every_offset_back",
    "bootstrap_seed_uri_restart": "backup_destroy_restore_brings_every_offset_back",
    "seed_cleared_rolling_restart_retention": "backup_destroy_restore_brings_every_offset_back",
    "topology_1_to_3": "leader_sigterm_hands_off_and_exits_within_drain_delay",
    "raft_failover": "leader_sigterm_hands_off_and_exits_within_drain_delay",
    "post_failover_write_committed": "leader_sigterm_hands_off_and_exits_within_drain_delay",
}

ROW_RE = re.compile(r"^\| `([^`]+)` \| `([^`]+)` \| `([^`]+)` \| (.*) \|$")


def load_receipt_script():
    """Load RECEIPT_FIELDS and SUITES from the hyphenated script file."""
    spec = importlib.util.spec_from_file_location("make_gke_release_receipt", RECEIPT_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def in_order(text: str) -> bool:
    """True when the three release steps appear in the required order."""
    first = text.index("tape-release-candidate.yml")
    second = text.index("git tag -a")
    third = text.index("gh workflow run tape-release.yml")
    return first < second < third


class ReleaseReceiptDocTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = DOC.read_text(encoding="utf-8")
        cls.receipt = load_receipt_script()

    def test_table_has_one_row_per_receipt_field(self) -> None:
        fields = list(self.receipt.RECEIPT_FIELDS)
        self.assertEqual(len(fields), 12)
        self.assertEqual(set(fields), set(EXPECTED_TEST))
        for field in fields:
            rows = [line for line in self.text.splitlines() if line.startswith(f"| `{field}` |")]
            self.assertEqual(len(rows), 1, f"{field}: expected one table row, found {len(rows)}")
            match = ROW_RE.match(rows[0])
            self.assertIsNotNone(match, f"{field}: row is not in the table shape")
            _, suite, test, _ = match.groups()
            self.assertIn(suite, self.receipt.SUITES, f"{field}: unknown suite {suite}")
            self.assertEqual(test, EXPECTED_TEST[field], f"{field}: wrong test name")

    def test_test_names_exist_in_the_rust_suites(self) -> None:
        sources = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (
                E2E_DIR / "operator_recovery.rs",
                E2E_DIR / "operator_restore.rs",
                E2E_DIR / "operator_ha.rs",
            )
        )
        for test in set(EXPECTED_TEST.values()):
            self.assertIn(f"fn {test}(", sources, f"no Rust test fn named {test}")

    def test_steps_are_in_order(self) -> None:
        self.assertIn("## The steps of a release", self.text)
        steps = self.text.split("## The steps of a release", 1)[1]
        steps = steps.split("\n## ", 1)[0]
        self.assertTrue(in_order(steps), "release steps are not in the required order")
        # Negative control: the same markers in the wrong order must fail.
        swapped = (
            "git tag -a \"tape@<version>\" <sha>\n"
            "gh workflow run tape-release-candidate.yml -f version=<version>\n"
            "gh workflow run tape-release.yml --ref \"tape@<version>\"\n"
        )
        self.assertFalse(in_order(swapped))

    def test_no_step_names_verify_tape_as_input(self) -> None:
        self.assertIn(MANUAL_HEADING, self.text)
        before_manual = self.text.split(MANUAL_HEADING, 1)[0]
        for forbidden in (
            "verify-tape.sh",
            "make-gke-run-evidence",
            "run.json",
            "images.json",
            "cleanup.json",
            "acceptance.json",
            "The five inputs",
            "tape.gke-release-receipt/v1",
        ):
            self.assertNotIn(forbidden, before_manual, f"release steps name {forbidden}")

    def test_manual_section_marks_verify_tape_as_manual(self) -> None:
        headings = re.findall(r"^## .*$", self.text, re.M)
        self.assertEqual(headings[-1], MANUAL_HEADING, "the manual section is not the last section")
        body = self.text.split(MANUAL_HEADING, 1)[1]
        self.assertIn("verify-tape.sh", body)
        self.assertIn("not a release input", MANUAL_HEADING + body)
        before = self.text.split(MANUAL_HEADING, 1)[0]
        self.assertNotIn("verify-tape.sh", before)

    def test_readme_and_status_mark_verify_tape_as_manual(self) -> None:
        readme_lines = README.read_text(encoding="utf-8").splitlines()
        self.assertIn(GATE_LINE, readme_lines, "the README Gate line must stay unchanged")
        prose = [
            line
            for line in readme_lines
            if "verify-tape.sh" in line and not line.startswith("- Gate:")
        ]
        self.assertGreaterEqual(len(prose), 1, "README has no prose line about verify-tape.sh")
        for line in prose:
            self.assertIn("not a release input", line)

        status_lines = [
            line
            for line in STATUS.read_text(encoding="utf-8").splitlines()
            if "gke-zonal-acceptance" in line
        ]
        self.assertEqual(len(status_lines), 1)
        self.assertIn("verify-tape.sh", status_lines[0])
        self.assertIn("not a release input", status_lines[0])


if __name__ == "__main__":
    unittest.main()
