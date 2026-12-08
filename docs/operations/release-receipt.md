# Release receipt

The receipt `tape-gke-receipt.json` (schema `tape.gke-release-receipt/v2`) and its sidecar `tape-gke-receipt.json.sha256` prove that one `tape-release-candidate` run passed all four GKE suites on the exact candidate image. The candidate run makes both files itself, in its job `result`, and uploads them in the artifact `tape-release-candidate-<run id>-<run attempt>`. `tape-release.yml` refuses a release without both files. No person makes the receipt by hand. Making the receipt costs nothing: the job `result` reads the evidence artifacts of the four suites and starts no GKE node. The paid part is the GKE run that produces that evidence. That run needs the owner's approval, with a cap in TWD, before anyone starts it.

## The 12 receipt fields

The receipt holds 12 fields. Each field comes from one step of one GKE suite. The Rust test prints an E2E_EVIDENCE line with the field, `scripts/make-gke-suite-result.py` collects the lines of one suite into a result file, and `scripts/make-gke-release-receipt.py` builds the receipt from the four result files. The list is `RECEIPT_FIELDS` in `crates/tape/tests/it/e2e.rs`.

| Field | Suite | Test | What it proves |
|---|---|---|---|
| `operator_reconcile_1x1` | `operator_recovery` | `replay_survives_the_serving_pod_replacement` | The operator reconciles a 1-replica Tape to a ready pod. |
| `append_replay_lifecycle` | `operator_recovery` | `replay_survives_the_serving_pod_replacement` | An appended event is replayed. |
| `pod_restart_data_retention` | `operator_recovery` | `replay_survives_the_serving_pod_replacement` | Ordered replay survives replacing the serving pod with its PVC kept. |
| `subscription_pull_ack_cursor` | `operator_recovery` | `replay_survives_the_serving_pod_replacement` | Pull and ack move the subscription cursor (helper `prove_subscription`, called by that test). |
| `subscription_lag_gauge` | `operator_recovery` | `replay_survives_the_serving_pod_replacement` | The `tape_subscription_lag` gauge follows the cursor (helper `prove_subscription`). |
| `gcs_backup` | `operator_restore` | `backup_destroy_restore_brings_every_offset_back` | A backup reaches the bucket. |
| `cold_restore_from_backup` | `operator_restore` | `backup_destroy_restore_brings_every_offset_back` | A new group restored from the backup serves every offset. |
| `bootstrap_seed_uri_restart` | `operator_restore` | `backup_destroy_restore_brings_every_offset_back` | A restart with the seed URI still set keeps the events. |
| `seed_cleared_rolling_restart_retention` | `operator_restore` | `backup_destroy_restore_brings_every_offset_back` | After the seed is cleared, a rolling restart keeps the events. |
| `topology_1_to_3` | `operator_ha` | `leader_sigterm_hands_off_and_exits_within_drain_delay` | The group scales from 1 to 3 replicas. |
| `raft_failover` | `operator_ha` | `leader_sigterm_hands_off_and_exits_within_drain_delay` | A survivor becomes leader after the leader stops. |
| `post_failover_write_committed` | `operator_ha` | `leader_sigterm_hands_off_and_exits_within_drain_delay` | Every replica replays the same events after the rejoin. |

The suite `operator_upgrade` (test `rolling_image_upgrade_loses_no_data`) has no receipt field, but its result file must say `ok`: the receipt is refused when any of the four suites failed or is missing.

## The steps of a release

1. Free checks first: `ci` and `release-free-gates` are green on the newest `main` commit. Name the commit `<sha>`. The runs are on the workflows page: `https://github.com/faberline/tape/actions/workflows/release-free-gates.yml`.
2. Candidate run (paid; the owner approves it first with a cap in TWD):

   ```bash
   gh workflow run tape-release-candidate.yml -f version=<version> -f commit=<sha> -f previous_image=<digest>
   ```

   `<digest>` is the previous release image, `ghcr.io/faberline/tape@sha256:<64 hex>`; see "The previous image (tape@0.5.0)" below.

   It runs the free gates, the builds, the image, the four GKE suites (`operator_recovery`, `operator_ha`, `operator_restore`, `operator_upgrade`) and the job `result`, which makes the receipt. A failed run is not rerun without a new approval. Record the run URL, the run id and the run attempt.
3. The annotated tag `tape@<version>` on the candidate commit. The owner makes it, after the candidate run is green and before the dispatch. No routine makes a tag.

   ```bash
   git tag -a "tape@<version>" <sha> -m "tape@<version>"
   git push origin "tape@<version>"
   ```

   The tag ruleset makes it immutable: it cannot be moved or deleted, so check `<sha>` and `<version>` before the push. `tape-release.yml` refuses a dispatch that is not on this exact tag.
4. Get the receipt from the candidate artifact:

   ```bash
   gh run download <run id> --repo faberline/tape -n tape-release-candidate-<run id>-<run attempt> -D candidate
   ```

   The folder then holds `tape-gke-receipt.json` and `tape-gke-receipt.json.sha256`. Run `ls candidate` and use the paths you see. Read the receipt before you use it: `python3 -m json.tool candidate/tape-gke-receipt.json`.
5. Make the four inputs of `tape-release.yml` (see "Make the four inputs of tape-release.yml" below).
6. Dispatch `tape-release.yml` on the tag. The owner approves it first, because the dispatch creates the release:

   ```bash
   gh workflow run tape-release.yml --ref "tape@<version>" -f version=<version> -f candidate_run_id=<run id> -f candidate_run_attempt=<run attempt> -f gke_receipt_b64="$gke_receipt_b64" -f gke_receipt_sha256="$gke_receipt_sha256" -f gke_receipt_sidecar_b64="$gke_receipt_sidecar_b64" -f gke_receipt_sidecar_sha256="$gke_receipt_sidecar_sha256"
   ```

   It takes the inputs `version` (semver, without the `tape@` prefix), `candidate_run_id` (the ID of the successful `tape-release-candidate` run) and `candidate_run_attempt` (the attempt of that run).
7. After the release exists, comment the release on each issue it fixes.

## The previous image (tape@0.5.0)

The input `previous_image` of `tape-release-candidate.yml` and `gke-test.yml` is:

```text
ghcr.io/faberline/tape@sha256:294c8668c85cf82ada3c35c0496f3f5098c625af71effffda5c4d8a84e4c6400
```

This is the `tape@0.5.0` image. The `ci` step that runs `scripts/ci/fetch_previous_tape.sh` prints `tape 0.5.0` from it. Read the digest from the repository with:

```bash
head -n 1 .github/previous-release-image
```

Check the image with `scripts/ci/fetch_previous_tape.sh /tmp/tape-previous`. It needs docker and a login to `ghcr.io`. The last line of its output is `tape 0.5.0`.

## What proves operator_upgrade before a release

Two options exist:

- (a) A single-suite dispatch of `gke-test.yml`:

  ```bash
  gh workflow run gke-test.yml -f suite=operator_upgrade -f previous_image=<digest above>
  ```

  It starts GKE nodes and costs money. The owner decides first.
- (b) The candidate run itself. `operator_upgrade` is one of the four suites of the candidate run (the `gke-e2e` job of `tape-release-candidate.yml`). Its result file must say `ok`. It gets `previous_image` from the candidate input.

This page starts no paid run and gives no approval. The seventh candidate run 47612716903 passed `operator_upgrade` on GKE.

## The four free gates

- The command is `bash scripts/release-free-gates.sh`. It runs, in this order: `bash scripts/raft_soak.sh`, `bash scripts/raft-implementor-build.sh`, `bash scripts/faberline-core-test.sh service-k8s storage-durable service-backup raft-core raft-runtime` and `python3 scripts/verify-release-contract.py --self-test`.
- `bash scripts/release-free-gates.sh --list` prints the four commands and runs nothing.
- The workflow `.github/workflows/release-free-gates.yml` runs the command on each push to `main` and on `workflow_dispatch`. It starts no GKE node and costs no GKE money.
- The result on the current `main` is in the runs of that workflow: `https://github.com/faberline/tape/actions/workflows/release-free-gates.yml`.
- The four gates last passed on 2026-11-18, before this workflow existed. A run on the current `main` replaces that date.

## Make the four inputs of tape-release.yml

Run these commands in the folder that holds the receipt of step 4 of "The steps of a release":

```bash
gke_receipt_b64="$(base64 -w0 tape-gke-receipt.json)"
gke_receipt_sha256="$(sha256sum tape-gke-receipt.json | cut -d' ' -f1)"
gke_receipt_sidecar_b64="$(base64 -w0 tape-gke-receipt.json.sha256)"
gke_receipt_sidecar_sha256="$(sha256sum tape-gke-receipt.json.sha256 | cut -d' ' -f1)"
```

On macOS, use `base64 | tr -d '\n'` in place of `base64 -w0`, and `shasum -a 256` in place of `sha256sum`.

| Variable | Input of `.github/workflows/tape-release.yml` |
|---|---|
| `gke_receipt_b64` | `gke_receipt_b64` |
| `gke_receipt_sha256` | `gke_receipt_sha256` |
| `gke_receipt_sidecar_b64` | `gke_receipt_sidecar_b64` |
| `gke_receipt_sidecar_sha256` | `gke_receipt_sidecar_sha256` |

The step `Decode and bind sanitized GKE receipt` enforces these rules:

- The base64 is canonical. It has no line breaks, its length is a multiple of 4, and it uses only `A-Za-z0-9+/` and `=` padding.
- The SHA-256 is 64 lowercase hex characters.
- The SHA-256 must match the decoded bytes.

The sidecar is hashed as its exact bytes, including the final newline.

## Check the receipt before dispatch

Two commands check the receipt. Neither makes the receipt.

- `scripts/verify-release-artifacts.sh`, with the required options of its usage block (`--repo`, `--tag`, `--commit`, `--candidate-run-id`, `--candidate-run-attempt`, `--mode candidate`):

  ```bash
  scripts/verify-release-artifacts.sh \
    --repo faberline/tape --tag tape@<version> --commit <40-hex commit> \
    --candidate-run-id <run id> --candidate-run-attempt <run attempt> \
    --mode candidate \
    --gke-receipt <path>/tape-gke-receipt.json \
    --gke-receipt-sidecar <path>/tape-gke-receipt.json.sha256
  ```

- `python3 scripts/verify-release-contract.py --self-test`

## Manual GCP acceptance (not a release input)

`acceptance/gcp/scripts/verify-tape.sh` stays in the repository as a manual tool for a zonal GCP acceptance with a backup bucket. It makes `acceptance.json` (schema `axiom.gcp.operator.acceptance.v1`). The release path does not read that file: the receipt is made from the four suite results of the candidate run. Run it by hand only when the owner asks. This is the only place of the page that names `verify-tape.sh`.
