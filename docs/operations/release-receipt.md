# Release receipt

The receipt `tape-gke-receipt.json` (schema `tape.gke-release-receipt/v1`) and its sidecar `tape-gke-receipt.json.sha256` prove that one `tape-release-candidate` run passed the GKE acceptance on the exact candidate image. `tape-release.yml` refuses a release without both files. Making the receipt costs nothing. The paid part is the GKE run that produces its evidence. That run needs the owner's approval, with a cap in TWD, before anyone starts it.

## Which command makes the receipt

Run this command. The option names come from `python3 scripts/make-gke-release-receipt.py --help`:

```bash
python3 scripts/make-gke-release-receipt.py \
  --candidate-manifest candidate/final-candidate-manifest.json \
  --run evidence/run.json \
  --images evidence/images.json \
  --acceptance evidence/acceptance.json \
  --cleanup evidence/cleanup.json \
  --output gke-receipt/tape-gke-receipt.json
```

The script writes two files. The first is the `--output` file. The second is the sidecar `<output>.sha256`, next to it. The sidecar has one line: `<lowercase sha256 hex>  tape-gke-receipt.json`, with two spaces and a final newline.

On any mismatch the script exits with `GKE receipt refused: <reason>` and writes nothing.

## The five inputs

| Option | File | Schema | What the script checks | Made by |
|---|---|---|---|---|
| `--candidate-manifest` | `final-candidate-manifest.json` | `cclab.tape.candidate-manifest.v1` | Repository `faberline/tape`, tag `tape@<version>`, source ref `refs/heads/main`, workflow `tape-release-candidate.yml`, every job `success`, three distinct image digests. | The job `final candidate receipt` of `tape-release-candidate.yml`. It uploads the file in the artifact `tape-release-candidate-<run id>-<run attempt>`, with `final-candidate-manifest.json.sha256`. |
| `--run` | `run.json` | `axiom.gcp.operator.run.v1` | Project, region and zone. `git_sha` equals the first 12 characters of the candidate commit. `git_dirty` is false. `image_provenance` is `prebuilt`. | `python3 scripts/make-gke-run-evidence.py`, see "Make run.json, images.json and cleanup.json". |
| `--images` | `images.json` | none | Must equal `{"tape": "ghcr.io/faberline/tape@<candidate root digest>"}`. | `python3 scripts/make-gke-run-evidence.py`, see "Make run.json, images.json and cleanup.json". |
| `--acceptance` | `acceptance.json` | `axiom.gcp.operator.acceptance.v1` | Every field of the Tape result is `passed`. Topology is 1 to 3 nodes. A failover makes a new leader with a higher term. | `bash acceptance/gcp/scripts/verify-tape.sh` in this repository, into `$EVIDENCE_DIR/acceptance.json`. |
| `--cleanup` | `cleanup.json` | `axiom.gcp.operator.cleanup.v1` | `status` is `clean`. The run ID, project, region and zone match the run. `preserved` equals `{"artifact_registry": true, "preexisting_apis": true}`. | `python3 scripts/make-gke-run-evidence.py`, see "Make run.json, images.json and cleanup.json". |

`scripts/make-gke-run-evidence.py` in this repository makes `run.json`, `images.json` and `cleanup.json`. It reads no cloud service: the person who runs it states the zone and the cleanup result.

## Make run.json, images.json and cleanup.json

Run this command in the folder that holds the candidate manifest and the acceptance evidence:

```bash
python3 scripts/make-gke-run-evidence.py \
  --candidate-manifest candidate/final-candidate-manifest.json \
  --acceptance evidence/acceptance.json \
  --zone <zone of the run, for example the region plus -b> \
  --cleanup-status clean \
  --output-dir evidence
```

The script writes `run.json`, `images.json` and `cleanup.json` into `--output-dir`. Then run the receipt command above on them. The rules:

- `run_id`, `project_id` and `region` come from `acceptance.json`. Each must be a non-empty string.
- The zone must start with the run region. For example, `asia-east1-b` belongs to `asia-east1`.
- `git_sha` is the first 12 characters of the candidate commit. The image is the candidate root digest.
- Pass `--cleanup-status clean` only after the job log of the GKE run shows that the run deleted its namespace. Any other value makes the script exit with `GKE evidence refused: cleanup status must be clean` and write nothing.
- The script checks every input before it writes a file. The receipt script then checks all five files again.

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
- (b) The candidate run itself. The `gke-e2e` job of `tape-release-candidate.yml` runs the matrix `operator_recovery`, `operator_ha`, `operator_restore` and `operator_upgrade`. It gets `previous_image` from the candidate input.

This page starts no paid run and gives no approval. `operator_upgrade` last failed on GKE in run 44305850703 (tape#210). Pull request 212 fixed it. No GKE run has proved the fix yet.

## The four free gates

- The command is `bash scripts/release-free-gates.sh`. It runs, in this order: `bash scripts/raft_soak.sh`, `bash scripts/raft-implementor-build.sh`, `bash scripts/faberline-core-test.sh service-k8s storage-durable service-backup raft-core raft-runtime` and `python3 scripts/verify-release-contract.py --self-test`.
- `bash scripts/release-free-gates.sh --list` prints the four commands and runs nothing.
- The workflow `.github/workflows/release-free-gates.yml` runs the command on each push to `main` and on `workflow_dispatch`. It starts no GKE node and costs no GKE money.
- The result on the current `main` is in the runs of that workflow: `https://github.com/faberline/tape/actions/workflows/release-free-gates.yml`.
- The four gates last passed on 2026-11-18, before this workflow existed. A run on the current `main` replaces that date.

## Make the four inputs of tape-release.yml

After the receipt exists, run these commands in the folder that holds `tape-gke-receipt.json` and `tape-gke-receipt.json.sha256`:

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

## Dispatch tape-release

`tape-release.yml` takes three more inputs:

- `version`: semver, without the `tape@` prefix.
- `candidate_run_id`: the ID of the successful `tape-release-candidate` run.
- `candidate_run_attempt`: the attempt of that run.

Dispatching `tape-release.yml` creates the release. It needs the owner's approval. This page does not give that approval.

## Check the receipt before dispatch

Two commands check the receipt. Neither makes it.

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
