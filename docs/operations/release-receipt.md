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
| `--run` | `run.json` | `axiom.gcp.operator.run.v1` | Project, region and zone. `git_sha` equals the first 12 characters of the candidate commit. `git_dirty` is false. `image_provenance` is `prebuilt`. | See the note below. |
| `--images` | `images.json` | none | Must equal `{"tape": "ghcr.io/faberline/tape@<candidate root digest>"}`. | See the note below. |
| `--acceptance` | `acceptance.json` | `axiom.gcp.operator.acceptance.v1` | Every field of the Tape result is `passed`. Topology is 1 to 3 nodes. A failover makes a new leader with a higher term. | `bash acceptance/gcp/scripts/verify-tape.sh` in this repository, into `$EVIDENCE_DIR/acceptance.json`. |
| `--cleanup` | `cleanup.json` | `axiom.gcp.operator.cleanup.v1` | `status` is `clean`. The run ID, project, region and zone match the run. `preserved` equals `{"artifact_registry": true, "preexisting_apis": true}`. | See the note below. |

No file in this repository makes `run.json`, `images.json` or `cleanup.json`. The GKE acceptance harness makes them. `.github/workflows/tape-test-image.yml` names that harness as `acceptance/gcp/scripts/run.sh` in faberline/workspace. It shows the environment that the harness takes: `PROJECT_ID`, `ACCEPTANCE_APPS=tape` and `TAPE_IMAGE`. The `gke-e2e` job of `tape-release-candidate.yml` uses faberline/aw `gke-test.yml`. That workflow uploads different evidence, such as rendered manifests and logs. It does not make these three files. Until the harness or a workflow step in this repository makes them, a `tape-release-candidate` run alone cannot make the receipt.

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
