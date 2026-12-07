#!/usr/bin/env python3
"""Create a public, redacted Tape GKE receipt from retained harness evidence."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import Any

CANDIDATE_SCHEMA = "cclab.tape.candidate-manifest.v1"
RECEIPT_SCHEMA = "tape.gke-release-receipt/v2"
SUITE_SCHEMA = "tape.gke-suite-result/v1"
SUITES = ("operator_recovery", "operator_ha", "operator_restore", "operator_upgrade")
REPOSITORY = "faberline/tape"
IMAGE_REPOSITORY = "ghcr.io/faberline/tape"
WORKFLOW_REF = (
    "faberline/tape/.github/workflows/"
    "tape-release-candidate.yml@refs/heads/main"
)
FINAL_JOBS = {
    "identity": "success",
    "build": "success",
    "tape-release-gates": "success",
    "manifest": "success",
    "ghcr-image-and-attest": "success",
    "verify-candidate": "success",
    "verify-libraries": "success",
    "test-client": "success",
    "gke-e2e": "success",
    "image-arm64": "success",
    "result": "success",
}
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


def fail(message: str) -> None:
    raise SystemExit(f"GKE receipt refused: {message}")


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def load_json(path: Path, label: str) -> tuple[bytes, dict[str, Any]]:
    if not path.is_file() or path.is_symlink():
        fail(f"{label} must be a regular file")
    raw = path.read_bytes()
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        fail(f"{label} is not valid JSON: {error}")
    if not isinstance(value, dict):
        fail(f"{label} must be a JSON object")
    return raw, value


def require_digest(value: object, label: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        fail(f"{label} is not an immutable SHA-256 digest")
    return value


def validate_candidate(raw: bytes, candidate: dict[str, Any]) -> dict[str, Any]:
    expected_keys = {
        "schema",
        "repository",
        "workflow_path",
        "workflow_id",
        "run_id",
        "run_attempt",
        "run_url",
        "source_ref",
        "workflow_ref",
        "commit",
        "version",
        "tag",
        "candidate_tag",
        "pr",
        "image",
        "artifacts",
        "sboms",
        "jobs",
    }
    if set(candidate) != expected_keys:
        fail("candidate manifest keys changed")
    if candidate.get("schema") != CANDIDATE_SCHEMA:
        fail("candidate manifest schema changed")
    if candidate.get("repository") != REPOSITORY:
        fail("candidate repository changed")
    version = candidate.get("version")
    commit = candidate.get("commit")
    run_id = candidate.get("run_id")
    run_attempt = candidate.get("run_attempt")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        fail("candidate version is invalid")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        fail("candidate commit is invalid")
    if not isinstance(run_id, str) or not run_id.isdigit():
        fail("candidate run ID is invalid")
    if not isinstance(run_attempt, str) or not run_attempt.isdigit():
        fail("candidate run attempt is invalid")
    if candidate.get("tag") != f"tape@{version}":
        fail("candidate release tag changed")
    if candidate.get("candidate_tag") != f"release-candidate-{run_id}-{run_attempt}":
        fail("candidate image tag is not run scoped")
    if candidate.get("source_ref") != "refs/heads/main":
        fail("candidate was not built from main")
    if candidate.get("workflow_ref") != WORKFLOW_REF:
        fail("candidate workflow identity changed")
    if candidate.get("jobs") != FINAL_JOBS:
        fail("candidate does not bind every required successful job")
    image = candidate.get("image")
    if not isinstance(image, dict) or set(image) != {
        "repository",
        "root_digest",
        "amd64_digest",
        "arm64_digest",
    }:
        fail("candidate image shape changed")
    if image.get("repository") != IMAGE_REPOSITORY:
        fail("candidate image repository changed")
    root = require_digest(image.get("root_digest"), "candidate root digest")
    amd64 = require_digest(image.get("amd64_digest"), "candidate amd64 digest")
    arm64 = require_digest(image.get("arm64_digest"), "candidate arm64 digest")
    if len({root, amd64, arm64}) != 3:
        fail("candidate root and child digests must be distinct")
    return {
        "repository": REPOSITORY,
        "version": version,
        "commit": commit,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "workflow_ref": WORKFLOW_REF,
        "manifest_sha256": sha256(raw),
        "root_digest": root,
        "amd64_digest": amd64,
        "arm64_digest": arm64,
    }


def validate_suites(suite_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    seen: set[str] = set()
    evidence: dict[str, str] = {}
    for suite in SUITES:
        path = suite_dir / f"{suite}.json"
        raw, result = load_json(path, f"{suite} result")
        if result.get("schema") != SUITE_SCHEMA:
            fail(f"{suite} result schema changed")
        if result.get("suite") != suite:
            fail(f"{suite} result belongs to a different suite")
        if result.get("ok") is not True:
            fail(f"{suite} result is not ok")
        steps = result.get("steps")
        if not isinstance(steps, list):
            fail(f"{suite} result steps are not a list")
        for step in steps:
            if not isinstance(step, dict):
                fail(f"{suite} result has a step that is not an object")
            field = step.get("receipt_field")
            if field is None:
                continue
            if field not in RECEIPT_FIELDS:
                fail(f"{suite} result names an unknown receipt field: {field}")
            if field in seen:
                fail(f"receipt field appears more than once: {field}")
            seen.add(field)
        evidence[f"{suite}_sha256"] = sha256(raw)
    missing = set(RECEIPT_FIELDS) - seen
    if missing:
        fail(f"receipt fields missing from the suite results: {', '.join(sorted(missing))}")
    functional = {field: "passed" for field in RECEIPT_FIELDS}
    return functional, evidence


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate-manifest", required=True, type=Path)
    parser.add_argument("--suite-results", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    candidate_raw, candidate_manifest = load_json(args.candidate_manifest, "candidate manifest")
    candidate = validate_candidate(candidate_raw, candidate_manifest)
    if not args.suite_results.is_dir() or args.suite_results.is_symlink():
        fail("suite results must be a directory")
    functional, evidence = validate_suites(args.suite_results)

    receipt = {
        "schema": RECEIPT_SCHEMA,
        "complete": True,
        "result": "passed",
        "candidate": candidate,
        "gke": {
            "image": f'{IMAGE_REPOSITORY}@{candidate["root_digest"]}',
            "image_provenance": "prebuilt",
            "functional": functional,
        },
        "evidence": evidence,
        "redaction": {
            "kubeconfig_retained": False,
            "token_retained": False,
            "secret_retained": False,
            "cluster_identity_retained": False,
            "command_output_retained": False,
        },
    }
    data = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if args.output.is_symlink():
        fail("output must not be a symlink")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_bytes(data)
    sidecar = args.output.with_name(args.output.name + ".sha256")
    if sidecar.is_symlink():
        fail("sidecar output must not be a symlink")
    sidecar.write_text(f"{sha256(data)}  {args.output.name}\n")


if __name__ == "__main__":
    main()
