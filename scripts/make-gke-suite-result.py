#!/usr/bin/env python3
"""Turn the evidence of one GKE suite into one suite result file.

The result (schema tape.gke-suite-result/v1) lists the steps of the suite in
log order, with the receipt field of each step. It keeps no other key of an
evidence line, because a detail can hold a pod name or an object key.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, NoReturn

SCHEMA = "tape.gke-suite-result/v1"
SUITES = ("operator_recovery", "operator_ha", "operator_restore", "operator_upgrade")
# Copy of RECEIPT_FIELDS in crates/tape/tests/it/e2e.rs.
RECEIPT_FIELDS = (
    "operator_reconcile_1x1",
    "append_replay_lifecycle",
    "subscription_pull_ack_cursor",
    "subscription_lag_gauge",
    "pod_restart_data_retention",
    "gcs_backup",
    "cold_restore_from_backup",
    "bootstrap_seed_uri_restart",
    "seed_cleared_rolling_restart_retention",
    "topology_1_to_3",
    "raft_failover",
    "post_failover_write_committed",
)
MARKER = "E2E_EVIDENCE "
SUCCEEDED = re.compile(r"(?m)^  succeeded: 1\s*$")


def refuse(message: str) -> NoReturn:
    raise SystemExit(f"GKE suite result refused: {message}")


def log_files(evidence_dir: Path) -> list[Path]:
    return [
        path
        for path in sorted(evidence_dir.glob("logs-*.txt"))
        if not path.name.endswith("-previous.txt")
    ]


def collect_steps(evidence_dir: Path, suite: str) -> list[dict[str, str | None]]:
    steps: list[dict[str, str | None]] = []
    for log in log_files(evidence_dir):
        text = log.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            index = line.find(MARKER)
            if index < 0:
                continue
            try:
                body = json.loads(line[index + len(MARKER) :].strip())
            except json.JSONDecodeError:
                refuse("invalid E2E_EVIDENCE line")
            if not isinstance(body, dict):
                refuse("invalid E2E_EVIDENCE line")
            if body.get("ok") is not True:
                refuse(f"step {body.get('step')} is not ok")
            if body.get("suite") != suite:
                refuse(f"evidence line of suite {body.get('suite')} in the {suite} folder")
            step = body.get("step")
            if not isinstance(step, str) or not step:
                refuse("step has no name")
            field = body.get("receipt_field")
            if field is not None and field not in RECEIPT_FIELDS:
                refuse(f"unknown receipt_field {field}")
            steps.append({"step": step, "receipt_field": field})
    return steps


def build_result(evidence_dir: Path, suite: str) -> dict[str, Any]:
    if not evidence_dir.is_dir():
        refuse("evidence folder is missing")
    status = evidence_dir / "test-job-status.yaml"
    if not status.is_file():
        refuse("test-job-status.yaml is missing")
    if not SUCCEEDED.search(status.read_text(encoding="utf-8", errors="replace")):
        refuse("the test Job did not succeed")
    if not log_files(evidence_dir):
        refuse("no log file")
    steps = collect_steps(evidence_dir, suite)
    if not steps:
        refuse("no E2E_EVIDENCE line")
    seen: set[str] = set()
    for step in steps:
        field = step["receipt_field"]
        if field is None:
            continue
        if field in seen:
            refuse(f"receipt_field {field} appears twice")
        seen.add(field)
    if suite != "operator_upgrade" and not seen:
        refuse(f"no receipt_field step in {suite}")
    return {"schema": SCHEMA, "suite": suite, "ok": True, "steps": steps}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--suite", required=True, choices=SUITES)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    # Every check runs before the write, so a refusal leaves no file.
    result = build_result(args.evidence_dir, args.suite)
    if args.output.is_symlink():
        refuse("output must not be a symlink")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, sort_keys=True, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
