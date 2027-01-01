#!/usr/bin/env bash
# Build dependencies only. The test runner takes the extension and Python code on stdin.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
out=${1:?Pass the destination image-ID file}
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
git archive HEAD scripts/gate-offline.Dockerfile pyproject.toml uv.lock README.md src | tar -xf - -C "$scratch"
cat scripts/gate-offline.Dockerfile scripts/clipper/browser.Dockerfile > "$scratch/Dockerfile"
docker build --iidfile "$out" "$scratch"
