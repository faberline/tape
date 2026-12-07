#!/usr/bin/env python3
"""Static and fixture oracle for Tape's build-once release contract."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
CANDIDATE_PATH = ROOT / ".github/workflows/tape-release-candidate.yml"
PROMOTION_PATH = ROOT / ".github/workflows/tape-release.yml"
GKE_MAKER = ROOT / "scripts/make-gke-release-receipt.py"
SUITE_FIXTURES = ROOT / "scripts/ci/fixtures/gke-suite-results"
CANDIDATE_VERIFIER = ROOT / "scripts/verify-release-candidate.sh"
ARTIFACT_VERIFIER = ROOT / "scripts/verify-release-artifacts.sh"
RECOVERY_SUITE = ROOT / "crates/tape/tests/it/e2e/operator_recovery.rs"
IMAGE_SUITE = ROOT / "crates/tape/tests/it/e2e/image.rs"
DOCKERFILE = ROOT / "Dockerfile.release"
CARGO_TOML = ROOT / "Cargo.toml"
BENCH_CARGO_TOML = ROOT / "crates/tape-bench/Cargo.toml"
STATEFULSET = ROOT / "k8s/base/statefulset.yaml"
OPERATOR_DEPLOYMENT = ROOT / "k8s/operator/namespaced/deployment.yaml"
PROMOTION_WORKFLOW_SHA256 = "9c91a905924fe44ac95a60bc6042b6569a47315a822428e2ff57b088a13aad82"
SUITE_SERVER_STATEFULSET_CONTAINER = (
    '    let server = container(&statefulset["spec"]["template"]["spec"], "server");'
)
SUITE_SERVER_POD_INVENTORY = (
    '    let server_ids = assert_pods_run(expected, SERVER_LABEL, "server", 1);'
)
GKE_SUITES = "[operator_recovery, operator_ha, operator_restore, operator_upgrade]"

TAPE_GATES = (
    "python3 scripts/verify-release-contract.py --self-test",
    "cargo test --locked --workspace",
    "cargo test --locked -p tape --features operator,backup",
    "cargo test --release --locked -p tape-bench --test tape_perf_gate",
    "uv run --python 3.13 --no-project scripts/meta/project_docs_contract.py check . --format json",
    "bash scripts/raft-implementor-build.sh",
    "bash scripts/raft_soak.sh",
)
LIBRARY_GATES = (
    "bash scripts/faberline-core-test.sh service-k8s storage-durable service-backup raft-core raft-runtime",
    "bash scripts/raft-implementor-build.sh",
)
CANDIDATE_JOBS = {
    "identity",
    "build",
    "tape-release-gates",
    "ghcr-image-and-attest",
    "manifest",
    "verify-candidate",
    "verify-libraries",
    "test-client",
    "gke-e2e",
    "image-arm64",
    "result",
}
RESULT_NEEDS = (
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
TARGETS = (
    "aarch64-apple-darwin",
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-unknown-linux-musl",
    "aarch64-unknown-linux-musl",
)


class ContractError(RuntimeError):
    pass


def fail(message: str) -> None:
    raise ContractError(message)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def top_block(text: str, key: str) -> str:
    lines = text.splitlines()
    marker = f"{key}:"
    try:
        start = lines.index(marker)
    except ValueError:
        fail(f"top-level {key} block is absent")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index] and not lines[index].startswith((" ", "\t")):
            end = index
            break
    return "\n".join(lines[start:end])


def workflow_inputs(text: str) -> set[str]:
    block = top_block(text, "on")
    if len(re.findall(r"^  workflow_dispatch:$", block, re.MULTILINE)) != 1:
        fail("workflow must have exactly one workflow_dispatch trigger")
    if re.search(r"^  (?:push|pull_request|schedule|workflow_call):", block, re.MULTILINE):
        fail("workflow has a non-manual trigger")
    return set(re.findall(r"^      ([a-z][a-z0-9_]*):$", block, re.MULTILINE))


def job_ids(text: str) -> set[str]:
    block = top_block(text, "jobs")
    return set(re.findall(r"^  ([a-z0-9][a-z0-9_-]*):$", block, re.MULTILINE))


def job_block(text: str, job: str) -> str:
    lines = text.splitlines()
    marker = f"  {job}:"
    try:
        start = lines.index(marker)
    except ValueError:
        fail(f"job {job} is absent")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if re.fullmatch(r"  [a-z0-9][a-z0-9_-]*:", lines[index]):
            end = index
            break
    return "\n".join(lines[start:end])


def step_block(job: str, name: str) -> str:
    lines = job.splitlines()
    marker = f"      - name: {name}"
    try:
        start = lines.index(marker)
    except ValueError:
        fail(f"step {name!r} is absent")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].startswith("      - "):
            end = index
            break
    return "\n".join(lines[start:end])


def run_script(step: str) -> str:
    lines = step.splitlines()
    for index, line in enumerate(lines):
        match = re.fullmatch(r"(\s*)run:\s*(.*)", line)
        if not match:
            continue
        indent = len(match.group(1))
        value = match.group(2)
        if value not in {"|", "|-", ">", ">-"}:
            return value
        body: list[str] = []
        for next_line in lines[index + 1 :]:
            if next_line and len(next_line) - len(next_line.lstrip()) <= indent:
                break
            body.append(next_line[indent + 2 :] if next_line else "")
        return "\n".join(body)
    fail("named step has no run command")


def exact_commands(script: str) -> tuple[str, ...]:
    commands = []
    for raw in script.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line == "set -euo pipefail":
            continue
        commands.append(line)
    return tuple(commands)


def all_run_scripts(text: str) -> list[str]:
    lines = text.splitlines()
    scripts: list[str] = []
    index = 0
    while index < len(lines):
        match = re.fullmatch(r"(\s*)(?:-\s+)?run:\s*(.*)", lines[index])
        if not match:
            index += 1
            continue
        indent = len(match.group(1))
        value = match.group(2)
        if value not in {"|", "|-", ">", ">-"}:
            scripts.append(value)
            index += 1
            continue
        body: list[str] = []
        index += 1
        while index < len(lines):
            line = lines[index]
            if line and len(line) - len(line.lstrip()) <= indent:
                break
            body.append(line[indent + 2 :] if line else "")
            index += 1
        scripts.append("\n".join(body))
    return scripts


def action_values(text: str) -> list[str]:
    values = []
    for line in text.splitlines():
        match = re.match(r"^\s*(?:-\s+)?uses:\s*([^\s#]+)", line)
        if match:
            values.append(match.group(1))
    return values


def assert_actions_pinned(label: str, text: str) -> None:
    values = action_values(text)
    if not values:
        fail(f"{label} has no parsed action references")
    for value in values:
        if not re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", value):
            fail(f"{label} has mutable action reference {value}")


def shell_tokens(line: str) -> list[str]:
    try:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = "#"
        return list(lexer)
    except ValueError:
        return []


def shell_fragments(script: str) -> list[list[str]]:
    logical = re.sub(r"\\\n[ \t]*", " ", script)
    fragments: list[list[str]] = []
    for line in logical.splitlines():
        tokens = shell_tokens(line.strip())
        if not tokens:
            continue
        start = 0
        for index, token in enumerate(tokens):
            if token in {";", "&&", "||", "|", "&"}:
                if index > start:
                    fragments.append(tokens[start:index])
                start = index + 1
        if start < len(tokens):
            fragments.append(tokens[start:])
    return fragments


def assert_no_shell_wrapper(tokens: list[str]) -> None:
    for token in tokens:
        if PurePosixPath(token).name not in {"bash", "sh", "zsh", "dash", "ksh"}:
            continue
        fail("promotion invokes a shell wrapper, which can hide a rebuild command")


def assert_no_rebuild(text: str) -> None:
    if any(value.startswith("docker/build-push-action@") for value in action_values(text)):
        fail("promotion invokes docker/build-push-action")
    forbidden = {
        ("docker", "build"),
        ("docker", "buildx", "build"),
        ("podman", "build"),
        ("buildah", "bud"),
        ("cargo", "build"),
        ("nix", "build"),
    }
    for script in all_run_scripts(text):
        pending = shell_fragments(script)
        while pending:
            tokens = pending.pop()
            if "eval" in tokens:
                fail("promotion contains eval, which can hide a rebuild command")
            assert_no_shell_wrapper(tokens)
            for sequence in forbidden:
                for index in range(0, len(tokens) - len(sequence) + 1):
                    if tuple(tokens[index : index + len(sequence)]) == sequence:
                        fail(f"promotion contains rebuild command: {' '.join(sequence)}")


def assert_reviewed_promotion_bytes(text: str) -> None:
    actual = hashlib.sha256(text.encode("utf-8")).hexdigest()
    if actual != PROMOTION_WORKFLOW_SHA256:
        fail(
            "promotion workflow bytes are not in the reviewed SHA-256 allowlist: "
            f"expected {PROMOTION_WORKFLOW_SHA256}, got {actual}"
        )


def assert_release_versions(
    cargo_toml: str,
    bench_toml: str,
    dockerfile: str,
    statefulset: str,
    operator_deployment: str,
) -> str:
    perf_target = '''[[test]]
name = "tape_perf_gate"
path = "tests/tape_perf_gate.rs"
test = false'''
    if bench_toml.count('name = "tape_perf_gate"') != 1 or bench_toml.count(perf_target) != 1:
        fail("Tape performance target must be opt-in with test = false")
    matches = re.findall(r'^version = "([0-9]+\.[0-9]+\.[0-9]+)"$', cargo_toml, re.MULTILINE)
    if len(matches) != 1:
        fail("Tape Cargo manifest must carry one exact package version")
    version = matches[0]
    if dockerfile.count(f"ARG TAPE_VERSION=tape@{version}") != 1:
        fail("release Dockerfile version does not match Tape Cargo version")
    expected_image = f"image: ghcr.io/faberline/tape:{version}"
    if statefulset.count(expected_image) != 1:
        fail("Tape StatefulSet image version does not match Tape Cargo version")
    if operator_deployment.count(expected_image) != 1:
        fail("Tape operator image version does not match Tape Cargo version")
    return version


def assert_suite_candidate_identity(recovery: str, image: str) -> None:
    for required in (
        "Expected::from_env()",
        "assert_pods_run(",
        "assert_runtime_version(",
        '"tape", "--version"',
    ):
        if required not in recovery:
            fail(f"GKE suite identity check lacks {required}")
    lines = recovery.splitlines()
    if lines.count(SUITE_SERVER_STATEFULSET_CONTAINER) != 1:
        fail("GKE suite identity check lacks operator-rendered server StatefulSet container")
    if lines.count(SUITE_SERVER_POD_INVENTORY) != 1:
        fail("GKE suite identity check lacks operator-rendered server pod inventory")
    for required in (
        'required_env("E2E_STANDALONE_IMAGE")',
        "Expected::from_env()",
        "expected.runtime_digest",
        '"--version"',
        "assert_version(",
    ):
        if required not in image:
            fail(f"image suite identity check lacks {required}")


def assert_gke_e2e(job: str) -> None:
    pin = re.search(
        r"^    uses: faberline/aw/\.github/workflows/gke-test\.yml@([0-9a-f]{40})$", job, re.MULTILINE
    )
    if not pin:
        fail("gke-e2e does not call the commit-pinned aw gke-test workflow")
    if f"      aw-ref: {pin.group(1)}\n" not in job:
        fail("gke-e2e aw-ref does not match the pinned aw commit")
    if f"        suite: {GKE_SUITES}\n" not in job:
        fail(f"gke-e2e does not run exactly the suites {GKE_SUITES}")
    if "operator_upgrade" not in job:
        fail("gke-e2e does not run operator_upgrade")
    for required in (
        "      image: ${{ needs.ghcr-image-and-attest.outputs.image_repo }}@${{ needs.ghcr-image-and-attest.outputs.root_digest }}\n",
        "      test-image: ${{ needs.test-client.outputs.image }}\n",
        "        E2E_EXPECTED_VERSION=${{ needs.identity.outputs.version }}\n",
        "        E2E_EXPECTED_GIT_SHA=${{ needs.identity.outputs.commit }}\n",
        "        E2E_EXPECTED_IMAGE=${{ needs.ghcr-image-and-attest.outputs.image_repo }}@${{ needs.ghcr-image-and-attest.outputs.root_digest }}\n",
        "        E2E_EXPECTED_RUNTIME_DIGEST=${{ needs.ghcr-image-and-attest.outputs.amd64_digest }}\n",
        "        E2E_PREVIOUS_IMAGE=${{ needs.identity.outputs.previous_image }}\n",
        "        E2E_BACKUP_BUCKET=tape-restore-drill-20261112\n",
    ):
        if required not in job:
            fail(f"gke-e2e does not bind the prebuilt candidate: {required.strip()}")


def assert_gke_receipt_step(result: str) -> None:
    download = (
        "      - uses: actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093 # v4.3.0\n"
        "        with:\n"
        "          pattern: gke-test-evidence-${{ github.run_id }}-${{ github.run_attempt }}-*\n"
    )
    if download not in result:
        fail("result job does not download the GKE suite evidence artifacts")
    step = step_block(result, "Build the GKE release receipt from the four suite results")
    if "continue-on-error" in step:
        fail("GKE release receipt step must not use continue-on-error")
    script = run_script(step)
    suites = GKE_SUITES.strip("[]").split(", ")
    for required in (
        "set -euo pipefail",
        "scripts/make-gke-suite-result.py",
        "scripts/make-gke-release-receipt.py",
        "--output candidate/tape-gke-receipt.json",
        "gke-evidence/gke-test-evidence-",
        *suites,
    ):
        if required not in script:
            fail(f"GKE release receipt step lacks {required}")
    for uploaded in ("candidate/tape-gke-receipt.json", "candidate/tape-gke-receipt.json.sha256"):
        if f"            {uploaded}\n" not in result:
            fail(f"result job does not upload {uploaded}")


def assert_candidate_job_count(verifier: str) -> None:
    block = re.search(r"validate_candidate_job_inventory\(\) \{\n(.*?)\n\}", verifier, re.DOTALL)
    if not block:
        fail("verify-release-artifacts.sh has no validate_candidate_job_inventory function")
    count = re.search(r"length == (\d+) and", block.group(1))
    names = re.search(r"\[\.\[\]\.name\] \| sort == \[([^\]]*)\]", block.group(1))
    if not count or not names:
        fail("validate_candidate_job_inventory has no job count or job name list")
    listed = re.findall(r'"([^"]+)"', names.group(1))
    if int(count.group(1)) != len(listed):
        fail(
            f"validate_candidate_job_inventory expects {count.group(1)} jobs but lists {len(listed)} names"
        )


def parse_needs(job: str) -> tuple[str, ...]:
    match = re.search(r"^    needs: \[([^]]+)\]$", job, re.MULTILINE)
    if not match:
        fail("result job has no inline needs list")
    return tuple(item.strip() for item in match.group(1).split(","))


def check_contract(candidate: str, promotion: str) -> None:
    supporting = {
        "GKE receipt maker": GKE_MAKER.read_text(),
        "candidate verifier": CANDIDATE_VERIFIER.read_text(),
        "artifact verifier": ARTIFACT_VERIFIER.read_text(),
        "GKE recovery suite": RECOVERY_SUITE.read_text(),
        "image suite": IMAGE_SUITE.read_text(),
        "release Dockerfile": DOCKERFILE.read_text(),
        "Tape Cargo manifest": CARGO_TOML.read_text(),
        "Tape bench Cargo manifest": BENCH_CARGO_TOML.read_text(),
        "Tape StatefulSet": STATEFULSET.read_text(),
        "Tape operator Deployment": OPERATOR_DEPLOYMENT.read_text(),
    }
    if workflow_inputs(candidate) != {"version", "commit", "previous_image"}:
        fail("candidate inputs must be exactly version, commit and previous_image")
    if workflow_inputs(promotion) != {
        "version",
        "candidate_run_id",
        "candidate_run_attempt",
        "gke_receipt_b64",
        "gke_receipt_sha256",
        "gke_receipt_sidecar_b64",
        "gke_receipt_sidecar_sha256",
    }:
        fail("promotion inputs changed")
    if job_ids(candidate) != CANDIDATE_JOBS:
        fail("candidate job inventory changed")
    if job_ids(promotion) != {"verify-inputs", "publish-release"}:
        fail("promotion job inventory changed")
    assert_actions_pinned("candidate", candidate)
    assert_actions_pinned("promotion", promotion)

    identity = run_script(step_block(job_block(candidate, "identity"), "Prove exact landed main candidate identity"))
    for required in (
        '[[ "$GITHUB_REF" == "refs/heads/main" ]]',
        '[[ "$REQUESTED_COMMIT" == "$GITHUB_SHA" ]]',
        'git merge-base --is-ancestor "$GITHUB_SHA" origin/main',
        'refs/tags/tape@${cargo_version}',
        'invalid previous_image input',
    ):
        if required not in identity:
            fail(f"candidate identity proof lacks {required}")

    build = run_script(step_block(job_block(candidate, "build"), "Build exact release candidate binary"))
    if build != 'cargo build --release --locked -p tape --bin tape --features "operator backup self-update issue" --target ${{ matrix.target }}':
        fail("candidate binary does not carry the exact release feature set")

    tape_commands = exact_commands(
        run_script(step_block(job_block(candidate, "tape-release-gates"), "Run declared Tape gates"))
    )
    if tape_commands != TAPE_GATES:
        fail("candidate Tape gate execution set changed")
    previous_fetch = (
        'scripts/ci/fetch_previous_tape.sh "$RUNNER_TEMP/tape-previous"',
        'echo "TAPE_PREVIOUS_BIN=$RUNNER_TEMP/tape-previous" >> "$GITHUB_ENV"',
    )
    gate_markers = (
        "cargo test --locked --workspace",
        "cargo test --locked -p tape --features operator,backup",
    )
    for job_id in sorted(job_ids(candidate)):
        block = job_block(candidate, job_id)
        positions = [block.find(marker) for marker in gate_markers if marker in block]
        if not positions:
            continue
        position = min(positions)
        if "- name: Fetch the previous release binary" not in block:
            fail(f"candidate job {job_id} runs the it tests without the previous release binary step")
        fetch = step_block(block, "Fetch the previous release binary")
        if exact_commands(run_script(fetch)) != previous_fetch:
            fail(f"candidate job {job_id} does not set TAPE_PREVIOUS_BIN from the previous release image")
        if block.find("- name: Fetch the previous release binary") > position:
            fail(f"candidate job {job_id} fetches the previous release binary after the tests")
    library_commands = exact_commands(
        run_script(step_block(job_block(candidate, "verify-libraries"), "Run required service and Raft library gates without GKE"))
    )
    if library_commands != LIBRARY_GATES:
        fail("candidate shared-library gate execution set changed")

    result = job_block(candidate, "result")
    if parse_needs(result) != RESULT_NEEDS:
        fail("final candidate receipt does not depend on every required job")
    for job in FINAL_JOBS:
        if job == "result":
            if not re.search(r'(?:"result"|result):"success"', result):
                fail("final candidate receipt lacks the result binding")
            continue
        binding = re.compile(
            rf'(?:"{re.escape(job)}"|{re.escape(job)}):'
            rf'"\$\{{\{{ needs\.{re.escape(job)}\.result \}}\}}"'
        )
        if not binding.search(result):
            fail(f"final candidate receipt lacks the {job} result binding")
    assert_gke_receipt_step(result)
    if 'schema:"cclab.tape.candidate-manifest.v1"' not in candidate:
        fail("candidate manifest schema changed")
    if '--mode full' not in run_script(step_block(job_block(candidate, "verify-candidate"), "Verify full run-scoped candidate supply chain")):
        fail("candidate does not run full supply-chain verification")

    assert_gke_e2e(job_block(candidate, "gke-e2e"))
    image_step = step_block(job_block(candidate, "image-arm64"), "Run the image suite on the candidate arm64 child")
    for required in (
        "E2E_STANDALONE_IMAGE: ${{ needs.ghcr-image-and-attest.outputs.image_repo }}@${{ needs.ghcr-image-and-attest.outputs.root_digest }}",
        "E2E_EXPECTED_GIT_SHA: ${{ needs.identity.outputs.commit }}",
        "E2E_EXPECTED_RUNTIME_DIGEST: ${{ needs.ghcr-image-and-attest.outputs.arm64_digest }}",
        '"e2e::image::"',
    ):
        if required not in image_step:
            fail(f"image-arm64 does not bind the prebuilt candidate: {required}")

    assert_no_rebuild(promotion)
    if promotion.count("--candidate-run-attempt") != 4:
        fail("promotion does not pass the exact run attempt to every verification")
    if '[[ "$GITHUB_REF" == "refs/tags/tape@${{ inputs.version }}" ]]' not in promotion:
        fail("promotion does not require the exact release tag")
    promote = run_script(step_block(job_block(promotion, "publish-release"), "Promote exact root digest to semver and safe latest"))
    if 'root_ref="${image_repo}@${root_digest}"' not in promote:
        fail("promotion source is not the immutable root digest")
    create_lines = [line.strip() for line in promote.splitlines() if "docker buildx imagetools create" in line]
    if len(create_lines) != 2 or any(not line.endswith('"$root_ref"') for line in create_lines):
        fail("promotion retag source is mutable")
    for required in (
        "candidate/tape-*.tar.gz candidate/tape-*.tar.gz.sha256 candidate/spdx-amd64.json candidate/spdx-arm64.json gke-receipt/tape-gke-receipt.json gke-receipt/tape-gke-receipt.json.sha256",
        "- GKE receipt SHA-256:",
        "- GKE receipt sidecar SHA-256:",
        "- Compatibility: no HTTP, CLI, OpenAPI shape, WAL format, snapshot format, CRD shape, or runtime storage default changed in this release.",
    ):
        if required not in promotion:
            fail(f"promotion release output lacks {required}")

    all_text = "\n".join(
        [
            candidate,
            promotion,
            supporting["GKE receipt maker"],
            supporting["release Dockerfile"],
        ]
    )
    if "LUMEN_" in all_text or "0.4.28" in all_text or "0.4.29" in all_text:
        fail("Tape release contract contains stale Lumen release semantics")
    if "tape.gke-release-receipt/v2" not in supporting["GKE receipt maker"] or "tape.gke-release-receipt/v2" not in supporting["artifact verifier"]:
        fail("GKE receipt schema is inconsistent")
    if '"tape-release-gates": "success"' not in supporting["GKE receipt maker"]:
        fail("GKE receipt maker does not require Tape gates")
    if '"tape-release-gates":"success"' not in supporting["candidate verifier"] or '"tape-release-gates":"success"' not in supporting["artifact verifier"]:
        fail("candidate verifiers do not require Tape gates")
    assert_suite_candidate_identity(supporting["GKE recovery suite"], supporting["image suite"])
    dockerfile = supporting["release Dockerfile"]
    assert_release_versions(
        supporting["Tape Cargo manifest"],
        supporting["Tape bench Cargo manifest"],
        dockerfile,
        supporting["Tape StatefulSet"],
        supporting["Tape operator Deployment"],
    )
    for required in (
        "ARG SOURCE=fetch",
        "AS binary-source-staged",
        "FROM binary-source-${SOURCE} AS binary-source",
        "COPY dist/linux/${TARGETARCH}/tape /tmp/tape",
    ):
        if required not in dockerfile:
            fail(f"release Dockerfile lacks {required}")
    for forbidden in ("ENV TAPE_DATA_DIR=", "VOLUME [", 'CMD ["serve"]'):
        if forbidden in dockerfile:
            fail("release preparation changed Tape runtime storage defaults")
    for line in dockerfile.splitlines():
        if line.startswith("FROM ") and "binary-source-${SOURCE}" not in line and "@sha256:" not in line:
            fail(f"release Dockerfile has mutable base image: {line}")
    assert_reviewed_promotion_bytes(promotion)


def replace_once(text: str, old: str, new: str, label: str) -> str:
    if text.count(old) != 1:
        fail(f"self-test fixture for {label} is not unique")
    return text.replace(old, new, 1)


def expect_static_failure(name: str, candidate: str, promotion: str) -> None:
    try:
        check_contract(candidate, promotion)
    except ContractError:
        return
    fail(f"negative control passed: {name}")


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n")


def write_sidecar(path: Path) -> None:
    path.with_name(path.name + ".sha256").write_text(f"{sha256(path)}  {path.name}\n")


def make_archive(path: Path, target: str) -> None:
    binary = b"#!/bin/sh\nprintf 'tape 0.6.0\\n'\n"
    readme = b"Tape release fixture\n"
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        directory = tarfile.TarInfo(f"tape-{target}/")
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o755
        archive.addfile(directory)
        for name, body, mode in (
            ("README.md", readme, 0o644),
            ("tape", binary, 0o755),
        ):
            info = tarfile.TarInfo(f"tape-{target}/{name}")
            info.size = len(body)
            info.mode = mode
            archive.addfile(info, io.BytesIO(body))


def run_checked(command: list[str], name: str, *, success: bool) -> None:
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    if result.returncode == 0 and not success:
        fail(f"negative control passed: {name}")
    if result.returncode != 0 and success:
        detail = (result.stderr or result.stdout).strip()
        fail(f"positive fixture failed: {name}: {detail}")


def fixture_command(root: Path, *, commit: str, attempt: str, receipt: Path, sidecar: Path) -> list[str]:
    return [
        "bash",
        str(ARTIFACT_VERIFIER),
        "--repo",
        "faberline/tape",
        "--tag",
        "tape@0.6.0",
        "--commit",
        commit,
        "--candidate-run-id",
        "42",
        "--candidate-run-attempt",
        attempt,
        "--mode",
        "fixture",
        "--candidate-receipt-dir",
        str(root / "candidate"),
        "--release-assets-dir",
        str(root / "release"),
        "--gke-receipt",
        str(receipt),
        "--gke-receipt-sidecar",
        str(sidecar),
    ]


def maker_command(root: Path, suite_results: Path, output: Path) -> list[str]:
    return [
        sys.executable,
        str(GKE_MAKER),
        "--candidate-manifest",
        str(root / "candidate/final-candidate-manifest.json"),
        "--suite-results",
        str(suite_results),
        "--output",
        str(output),
    ]


def build_fixture(root: Path) -> str:
    candidate = root / "candidate"
    release = root / "release"
    evidence = root / "evidence"
    candidate.mkdir()
    release.mkdir()
    evidence.mkdir()
    artifacts = []
    for target in TARGETS:
        archive = candidate / f"tape-{target}.tar.gz"
        make_archive(archive, target)
        write_sidecar(archive)
        sidecar = archive.with_name(archive.name + ".sha256")
        artifacts.append(
            {
                "target": target,
                "archive": archive.name,
                "archive_sha256": sha256(archive),
                "sidecar": sidecar.name,
                "sidecar_sha256": sha256(sidecar),
            }
        )
    for arch in ("amd64", "arm64"):
        write_json(candidate / f"spdx-{arch}.json", {"spdxVersion": "SPDX-2.3"})
    commit = "a" * 40
    root_digest = "sha256:" + "1" * 64
    manifest = {
        "schema": "cclab.tape.candidate-manifest.v1",
        "repository": "faberline/tape",
        "workflow_path": ".github/workflows/tape-release-candidate.yml",
        "workflow_id": 1,
        "run_id": "42",
        "run_attempt": "3",
        "run_url": "https://github.com/faberline/tape/actions/runs/42/attempts/3",
        "source_ref": "refs/heads/main",
        "workflow_ref": "faberline/tape/.github/workflows/tape-release-candidate.yml@refs/heads/main",
        "commit": commit,
        "version": "0.6.0",
        "tag": "tape@0.6.0",
        "candidate_tag": "release-candidate-42-3",
        "pr": {"number": 1, "url": "https://github.com/faberline/axiom/pull/1"},
        "image": {
            "repository": "ghcr.io/faberline/tape",
            "root_digest": root_digest,
            "amd64_digest": "sha256:" + "2" * 64,
            "arm64_digest": "sha256:" + "3" * 64,
        },
        "artifacts": artifacts,
        "sboms": {
            "amd64": {"file": "spdx-amd64.json", "sha256": sha256(candidate / "spdx-amd64.json")},
            "arm64": {"file": "spdx-arm64.json", "sha256": sha256(candidate / "spdx-arm64.json")},
        },
        "jobs": FINAL_JOBS,
    }
    manifest_path = candidate / "final-candidate-manifest.json"
    write_json(manifest_path, manifest)
    write_sidecar(manifest_path)
    suite_results = evidence / "suite-results"
    suite_results.mkdir()
    for source in sorted(SUITE_FIXTURES.glob("*.json")):
        shutil.copy2(source, suite_results / source.name)
    receipt = root / "tape-gke-receipt.json"
    run_checked(
        maker_command(root, suite_results, receipt),
        "GKE receipt fixture",
        success=True,
    )
    for source in [
        *(candidate / f"tape-{target}.tar.gz" for target in TARGETS),
        *(candidate / f"tape-{target}.tar.gz.sha256" for target in TARGETS),
        candidate / "spdx-amd64.json",
        candidate / "spdx-arm64.json",
        receipt,
        receipt.with_name(receipt.name + ".sha256"),
    ]:
        shutil.copy2(source, release / source.name)
    return commit


def self_test() -> None:
    candidate = CANDIDATE_PATH.read_text()
    promotion = PROMOTION_PATH.read_text()
    original_hashes = {
        path: sha256(path) for path in (CANDIDATE_PATH, PROMOTION_PATH, RECOVERY_SUITE, IMAGE_SUITE)
    }
    check_contract(candidate, promotion)
    artifact_verifier = ARTIFACT_VERIFIER.read_text()
    assert_candidate_job_count(artifact_verifier)
    try:
        assert_candidate_job_count(artifact_verifier.replace("length == 18 and", "length == 17 and", 1))
    except ContractError:
        pass
    else:
        fail("negative control passed: candidate job count 17 for 18 names")

    static_mutations = {
        "tag-first-build": (
            candidate,
            replace_once(promotion, "on:\n  workflow_dispatch:", 'on:\n  push:\n    tags: ["tape@*"]\n  workflow_dispatch:', "tag-first-build"),
        ),
        "mutable-action-tag": (
            replace_once(
                candidate,
                "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n        with:\n          ref: ${{ github.sha }}",
                "actions/checkout@v4\n        with:\n          ref: ${{ github.sha }}",
                "mutable-action-tag",
            ),
            promotion,
        ),
        "missing-tape-gate-comment-fake": (
            replace_once(candidate, "          cargo test --locked -p tape --features operator,backup\n", "          # cargo test --locked -p tape --features operator,backup\n", "missing-tape-gate-comment-fake"),
            promotion,
        ),
        "missing-tape-gate-quoted-fake": (
            replace_once(candidate, "          cargo test --release --locked -p tape-bench --test tape_perf_gate\n", "          echo 'cargo test --release --locked -p tape-bench --test tape_perf_gate'\n", "missing-tape-gate-quoted-fake"),
            promotion,
        ),
        "missing-library-gate": (
            replace_once(candidate, "          bash scripts/faberline-core-test.sh service-k8s storage-durable service-backup raft-core raft-runtime\n", "          # bash scripts/faberline-core-test.sh service-k8s storage-durable service-backup raft-core raft-runtime\n", "missing-library-gate"),
            promotion,
        ),
        "gate-job-drops-previous-binary": (
            replace_once(
                candidate,
                '      - name: Fetch the previous release binary\n        shell: bash\n        run: |\n          set -euo pipefail\n          scripts/ci/fetch_previous_tape.sh "$RUNNER_TEMP/tape-previous"\n          echo "TAPE_PREVIOUS_BIN=$RUNNER_TEMP/tape-previous" >> "$GITHUB_ENV"\n',
                "",
                "gate-job-drops-previous-binary",
            ),
            promotion,
        ),
        "gke-e2e-aw-ref-drift": (
            replace_once(candidate, "      aw-ref: c8311b56e36f05c8a89ee82c4fbce7fe46152b6e\n", "      aw-ref: main\n", "gke-e2e-aw-ref-drift"),
            promotion,
        ),
        "gke-e2e-root-digest-swap": (
            replace_once(
                candidate,
                "        E2E_EXPECTED_RUNTIME_DIGEST=${{ needs.ghcr-image-and-attest.outputs.amd64_digest }}\n",
                "        E2E_EXPECTED_RUNTIME_DIGEST=${{ needs.ghcr-image-and-attest.outputs.root_digest }}\n",
                "gke-e2e-root-digest-swap",
            ),
            promotion,
        ),
        "gke-e2e-drops-a-suite": (
            replace_once(candidate, f"        suite: {GKE_SUITES}\n", "        suite: [operator_recovery]\n", "gke-e2e-drops-a-suite"),
            promotion,
        ),
        "gke-e2e-drops-operator-upgrade": (
            replace_once(candidate, f"        suite: {GKE_SUITES}\n", "        suite: [operator_recovery, operator_ha]\n", "gke-e2e-drops-operator-upgrade"),
            promotion,
        ),
        "gke-e2e-drops-operator-restore": (
            replace_once(candidate, f"        suite: {GKE_SUITES}\n", "        suite: [operator_recovery, operator_ha, operator_upgrade]\n", "gke-e2e-drops-operator-restore"),
            promotion,
        ),
        "gke-e2e-drops-backup-bucket": (
            replace_once(candidate, "        E2E_BACKUP_BUCKET=tape-restore-drill-20261112\n", "", "gke-e2e-drops-backup-bucket"),
            promotion,
        ),
        "receipt-step-continue-on-error": (
            replace_once(
                candidate,
                "      - name: Build the GKE release receipt from the four suite results\n        shell: bash\n",
                "      - name: Build the GKE release receipt from the four suite results\n        shell: bash\n        continue-on-error: true\n",
                "receipt-step-continue-on-error",
            ),
            promotion,
        ),
        "receipt-step-missing": (
            replace_once(candidate, "      - name: Build the GKE release receipt from the four suite results\n", "      - name: Something else\n", "receipt-step-missing"),
            promotion,
        ),
        "receipt-not-uploaded": (
            replace_once(candidate, "            candidate/tape-gke-receipt.json.sha256\n", "", "receipt-not-uploaded"),
            promotion,
        ),
        "gke-e2e-drops-previous-image": (
            replace_once(
                candidate,
                "        E2E_PREVIOUS_IMAGE=${{ needs.identity.outputs.previous_image }}\n",
                "",
                "gke-e2e-drops-previous-image",
            ),
            promotion,
        ),
        "image-arm64-amd64-child": (
            replace_once(
                candidate,
                "          E2E_EXPECTED_RUNTIME_DIGEST: ${{ needs.ghcr-image-and-attest.outputs.arm64_digest }}\n",
                "          E2E_EXPECTED_RUNTIME_DIGEST: ${{ needs.ghcr-image-and-attest.outputs.amd64_digest }}\n",
                "image-arm64-amd64-child",
            ),
            promotion,
        ),
        "missing-result-binding": (
            replace_once(candidate, "needs: [identity, build, tape-release-gates, manifest", "needs: [identity, build, manifest", "missing-result-binding"),
            promotion,
        ),
        "promotion-rebuild-command": (
            candidate,
            replace_once(
                promotion,
                "      pull-requests: read\n    steps:\n",
                "      pull-requests: read\n    steps:\n      - run: docker build .\n",
                "promotion-rebuild-command",
            ),
        ),
        "promotion-rebuild-line-continuation": (
            candidate,
            replace_once(
                promotion,
                "      pull-requests: read\n    steps:\n",
                "      pull-requests: read\n    steps:\n      - run: |\n          docker \\\n            build .\n",
                "promotion-rebuild-line-continuation",
            ),
        ),
        "promotion-rebuild-shell-wrapper": (
            candidate,
            replace_once(
                promotion,
                "      pull-requests: read\n    steps:\n",
                "      pull-requests: read\n    steps:\n      - run: bash -c 'docker build .'\n",
                "promotion-rebuild-shell-wrapper",
            ),
        ),
        "promotion-rebuild-shell-path-wrapper": (
            candidate,
            replace_once(
                promotion,
                "      pull-requests: read\n    steps:\n",
                "      pull-requests: read\n    steps:\n      - run: /bin/bash -c 'docker build .'\n",
                "promotion-rebuild-shell-path-wrapper",
            ),
        ),
        "promotion-rebuild-shell-option-wrapper": (
            candidate,
            replace_once(
                promotion,
                "      pull-requests: read\n    steps:\n",
                "      pull-requests: read\n    steps:\n      - run: bash --noprofile -c 'docker build .'\n",
                "promotion-rebuild-shell-option-wrapper",
            ),
        ),
        "promotion-rebuild-shell-variable-wrapper": (
            candidate,
            replace_once(
                promotion,
                "      pull-requests: read\n    steps:\n",
                "      pull-requests: read\n    steps:\n      - run: |\n          cmd='docker build .'\n          bash -c \"$cmd\"\n",
                "promotion-rebuild-shell-variable-wrapper",
            ),
        ),
        "promotion-rebuild-dynamic-shell-command": (
            candidate,
            replace_once(
                promotion,
                "      pull-requests: read\n    steps:\n",
                "      pull-requests: read\n    steps:\n      - run: |\n          runner=bash\n          \"$runner\" -c 'docker build .'\n",
                "promotion-rebuild-dynamic-shell-command",
            ),
        ),
        "promotion-mutable-source": (
            candidate,
            replace_once(promotion, 'docker buildx imagetools create --tag "$semver_ref" "$root_ref"', 'docker buildx imagetools create --tag "$semver_ref" "${image_repo}:${version}"', "promotion-mutable-source"),
        ),
        "missing-run-attempt": (
            candidate,
            promotion.replace("candidate_run_attempt", "candidate_attempt_removed"),
        ),
        "missing-receipt-sidecar-hash": (
            candidate,
            promotion.replace("gke_receipt_sidecar_sha256", "gke_sidecar_hash_removed"),
        ),
    }
    for name, (candidate_mutation, promotion_mutation) in static_mutations.items():
        expect_static_failure(name, candidate_mutation, promotion_mutation)

    cargo = CARGO_TOML.read_text()
    bench = BENCH_CARGO_TOML.read_text()
    dockerfile = DOCKERFILE.read_text()
    statefulset = STATEFULSET.read_text()
    operator = OPERATOR_DEPLOYMENT.read_text()
    version = assert_release_versions(cargo, bench, dockerfile, statefulset, operator)
    version_mutations = {
        "perf-target-default-selection": (
            cargo,
            replace_once(
                bench,
                'path = "tests/tape_perf_gate.rs"\ntest = false',
                'path = "tests/tape_perf_gate.rs"',
                "perf-target-default-selection",
            ),
            dockerfile,
            statefulset,
            operator,
        ),
        "cargo-version-pin": (
            replace_once(
                cargo,
                f'version = "{version}"',
                'version = "9.9.9"',
                "cargo-version-pin",
            ),
            bench,
            dockerfile,
            statefulset,
            operator,
        ),
        "dockerfile-version-pin": (
            cargo,
            bench,
            replace_once(
                dockerfile,
                f"ARG TAPE_VERSION=tape@{version}",
                "ARG TAPE_VERSION=tape@9.9.9",
                "dockerfile-version-pin",
            ),
            statefulset,
            operator,
        ),
        "statefulset-version-pin": (
            cargo,
            bench,
            dockerfile,
            replace_once(
                statefulset,
                f"image: ghcr.io/faberline/tape:{version}",
                "image: ghcr.io/faberline/tape:9.9.9",
                "statefulset-version-pin",
            ),
            operator,
        ),
        "operator-version-pin": (
            cargo,
            bench,
            dockerfile,
            statefulset,
            replace_once(
                operator,
                f"image: ghcr.io/faberline/tape:{version}",
                "image: ghcr.io/faberline/tape:9.9.9",
                "operator-version-pin",
            ),
        ),
    }
    for name, values in version_mutations.items():
        try:
            assert_release_versions(*values)
        except ContractError:
            continue
        fail(f"negative control passed: {name}")

    recovery = RECOVERY_SUITE.read_text()
    image_suite = IMAGE_SUITE.read_text()
    assert_suite_candidate_identity(recovery, image_suite)
    suite_mutations = {
        "suite-statefulset-server-container": (
            replace_once(
                recovery,
                SUITE_SERVER_STATEFULSET_CONTAINER,
                SUITE_SERVER_STATEFULSET_CONTAINER.replace('"server")', '"tape")'),
                "suite-statefulset-server-container",
            ),
            image_suite,
            "GKE suite identity check lacks operator-rendered server StatefulSet container",
        ),
        "suite-server-pod-inventory": (
            replace_once(
                recovery,
                SUITE_SERVER_POD_INVENTORY,
                SUITE_SERVER_POD_INVENTORY.replace('"server", 1', '"tape", 1'),
                "suite-server-pod-inventory",
            ),
            image_suite,
            "GKE suite identity check lacks operator-rendered server pod inventory",
        ),
        "image-suite-skips-runtime-digest": (
            recovery,
            image_suite.replace("expected.runtime_digest", "expected.root_digest"),
            "image suite identity check lacks expected.runtime_digest",
        ),
    }
    for name, (mutation, image_mutation, expected) in suite_mutations.items():
        try:
            assert_suite_candidate_identity(mutation, image_mutation)
        except ContractError as error:
            if str(error) != expected:
                fail(f"negative control {name} failed for the wrong reason: {error}")
            continue
        fail(f"negative control passed: {name}")

    with tempfile.TemporaryDirectory(prefix="tape-release-contract-") as tmp:
        fixture = Path(tmp)
        commit = build_fixture(fixture)
        receipt = fixture / "tape-gke-receipt.json"
        receipt_sidecar = fixture / "tape-gke-receipt.json.sha256"
        run_checked(
            fixture_command(fixture, commit=commit, attempt="3", receipt=receipt, sidecar=receipt_sidecar),
            "release fixture",
            success=True,
        )
        run_checked(
            fixture_command(fixture, commit="b" * 40, attempt="3", receipt=receipt, sidecar=receipt_sidecar),
            "wrong-commit",
            success=False,
        )
        run_checked(
            fixture_command(fixture, commit=commit, attempt="4", receipt=receipt, sidecar=receipt_sidecar),
            "wrong-run-attempt",
            success=False,
        )
        bad_receipt = json.loads(receipt.read_text())
        bad_receipt["candidate"]["root_digest"] = "sha256:" + "4" * 64
        bad_receipt_path = fixture / "wrong-image-receipt.json"
        write_json(bad_receipt_path, bad_receipt)
        bad_receipt_sidecar = fixture / "wrong-image-receipt.json.sha256"
        bad_receipt_sidecar.write_text(f"{sha256(bad_receipt_path)}  tape-gke-receipt.json\n")
        run_checked(
            fixture_command(fixture, commit=commit, attempt="3", receipt=bad_receipt_path, sidecar=bad_receipt_sidecar),
            "wrong-image-digest",
            success=False,
        )
        bad_sidecar = fixture / "bad-receipt-sidecar.sha256"
        bad_sidecar.write_text(f"{'0' * 64}  tape-gke-receipt.json\n")
        run_checked(
            fixture_command(fixture, commit=commit, attempt="3", receipt=receipt, sidecar=bad_sidecar),
            "receipt-sidecar-mismatch",
            success=False,
        )
        missing_suite = fixture / "evidence/missing-suite-results"
        shutil.copytree(fixture / "evidence/suite-results", missing_suite)
        (missing_suite / "operator_ha.json").unlink()
        run_checked(
            maker_command(fixture, missing_suite, fixture / "missing-suite-receipt.json"),
            "missing-gke-suite-result",
            success=False,
        )
        failed_suite = fixture / "evidence/failed-suite-results"
        shutil.copytree(fixture / "evidence/suite-results", failed_suite)
        restore = json.loads((failed_suite / "operator_restore.json").read_text())
        restore["ok"] = False
        write_json(failed_suite / "operator_restore.json", restore)
        run_checked(
            maker_command(fixture, failed_suite, fixture / "failed-receipt.json"),
            "failed-gke-suite-result",
            success=False,
        )
        missing_field_suite = fixture / "evidence/missing-field-suite-results"
        shutil.copytree(fixture / "evidence/suite-results", missing_field_suite)
        ha = json.loads((missing_field_suite / "operator_ha.json").read_text())
        ha["steps"] = [step for step in ha["steps"] if step.get("receipt_field") != "raft_failover"]
        write_json(missing_field_suite / "operator_ha.json", ha)
        run_checked(
            maker_command(fixture, missing_field_suite, fixture / "missing-field-receipt.json"),
            "missing-gke-receipt-field",
            success=False,
        )
        duplicated_field_suite = fixture / "evidence/duplicated-field-suite-results"
        shutil.copytree(fixture / "evidence/suite-results", duplicated_field_suite)
        recovery = json.loads((duplicated_field_suite / "operator_recovery.json").read_text())
        recovery["steps"].append({"step": "duplicate", "receipt_field": "gcs_backup"})
        write_json(duplicated_field_suite / "operator_recovery.json", recovery)
        run_checked(
            maker_command(fixture, duplicated_field_suite, fixture / "duplicated-field-receipt.json"),
            "duplicated-gke-receipt-field",
            success=False,
        )

    for path, before in original_hashes.items():
        if sha256(path) != before:
            fail(f"self-test did not restore {path.relative_to(ROOT)} byte for byte")
    print("release contract self-test passed: positive fixture plus 37 negative mutations")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    try:
        if args.self_test:
            self_test()
        else:
            check_contract(CANDIDATE_PATH.read_text(), PROMOTION_PATH.read_text())
            print("release contract passed")
    except ContractError as error:
        raise SystemExit(f"release contract refused: {error}") from error


if __name__ == "__main__":
    main()
