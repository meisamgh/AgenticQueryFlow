#!/usr/bin/env bash
# Run from anywhere. Pass an empty output directory and optionally PYTHON.
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "${1:?Supply an output directory}"
out="$(cd "$1" && pwd)"
work="$(mktemp -d)"
trap 'rmdir "$work" 2>/dev/null || true' EXIT
export OTEL_SDK_DISABLED=true CREWAI_TRACING_ENABLED=false
export CREWAI_STORAGE_DIR="$work/crew"
for revision in 6c7b91c 33a75b7 69cb1f8 e84bf99 3d86240 HEAD; do
    sha="$(git -C "$root" rev-parse "$revision^{commit}")"
    # Each source tree is extracted from Git, including HEAD.
    mkdir -p "$work/$sha"
    git -C "$root" archive "$sha" src | tar -xf - -C "$work/$sha"
    PYTHONPATH="$work/$sha/src" "${PYTHON:-python}" "$root/benchmarks/run_recovery_holdout.py" \
        > "$out/$revision-$sha.jsonl" 2> "$out/$revision-$sha.stderr"
done
printf 'Raw results: %s\nTemporary imported trees: %s\n' "$out" "$work"
