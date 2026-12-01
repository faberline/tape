#!/usr/bin/env python3
"""Make run.json, images.json and cleanup.json for the GKE receipt maker.

The inputs are the candidate manifest, the functional acceptance evidence,
the zone of the run and the cleanup result that the person who ran the
GKE suite states. The script reads no cloud service. It checks every input
before it writes any file.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RECEIPT_MAKER = ROOT / "scripts" / "make-gke-release-receipt.py"


def load_receipt_maker() -> Any:
    spec = importlib.util.spec_from_file_location(
        "make_gke_release_receipt", RECEIPT_MAKER
    )
    if spec is None or spec.loader is None:
        raise SystemExit(f"GKE evidence refused: cannot load {RECEIPT_MAKER}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def refuse(message: str) -> None:
    raise SystemExit(f"GKE evidence refused: {message}")


def non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        refuse(f"acceptance.json lacks {name}")
    return value


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--candidate-manifest", required=True, type=Path)
    parser.add_argument("--acceptance", required=True, type=Path)
    parser.add_argument("--zone", required=True)
    parser.add_argument("--cleanup-status", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()

    receipt = load_receipt_maker()
    raw, manifest = receipt.load_json(args.candidate_manifest, "candidate manifest")
    candidate = receipt.validate_candidate(raw, manifest)

    _, acceptance = receipt.load_json(args.acceptance, "GKE functional evidence")
    run_id = non_empty_str(acceptance.get("run_id"), "run_id")
    project_id = non_empty_str(acceptance.get("project_id"), "project_id")
    region = non_empty_str(acceptance.get("region"), "region")

    if not re.fullmatch(re.escape(region) + r"-[a-z]", args.zone):
        refuse("zone does not belong to the run region")
    if args.cleanup_status != "clean":
        refuse("cleanup status must be clean")
    if args.output_dir.is_symlink():
        refuse("output dir must not be a symlink")

    args.output_dir.mkdir(parents=True, exist_ok=True)

    run = {
        "schema": "axiom.gcp.operator.run.v1",
        "run_id": run_id,
        "project_id": project_id,
        "region": region,
        "gke_zone": args.zone,
        "git_sha": candidate["commit"][:12],
        "git_dirty": False,
        "image_provenance": "prebuilt",
    }
    images = {"tape": f'{receipt.IMAGE_REPOSITORY}@{candidate["root_digest"]}'}
    cleanup = {
        "schema": "axiom.gcp.operator.cleanup.v1",
        "run_id": run_id,
        "status": "clean",
        "project_id": project_id,
        "region": region,
        "gke_zone": args.zone,
        "preserved": {"artifact_registry": True, "preexisting_apis": True},
    }

    outputs = (
        ("run.json", run),
        ("images.json", images),
        ("cleanup.json", cleanup),
    )
    for name, value in outputs:
        path = args.output_dir / name
        path.write_text(json.dumps(value, sort_keys=True, indent=2) + "\n")
    for name, _ in outputs:
        print(f"wrote {args.output_dir / name}")


if __name__ == "__main__":
    main()
