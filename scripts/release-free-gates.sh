#!/usr/bin/env bash
# Runs the four release gates that ci does not run and that cost no GKE money.
# `--list` prints the four commands in order and runs nothing.
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

GATES=(
  "bash scripts/raft_soak.sh"
  "bash scripts/raft-implementor-build.sh"
  "bash scripts/faberline-core-test.sh service-k8s storage-durable service-backup raft-core raft-runtime"
  "python3 scripts/verify-release-contract.py --self-test"
)

if [[ $# -gt 1 ]] || { [[ $# -eq 1 ]] && [[ "$1" != "--list" ]]; }; then
  echo "usage: scripts/release-free-gates.sh [--list]" >&2
  exit 2
fi

if [[ "${1:-}" == "--list" ]]; then
  printf '%s\n' "${GATES[@]}"
  exit 0
fi

total=${#GATES[@]}
for i in "${!GATES[@]}"; do
  n=$((i + 1))
  echo "==> gate ${n}/${total}: ${GATES[$i]}"
  bash -c "${GATES[$i]}"
done
echo "release free gates: all ${total} passed"
