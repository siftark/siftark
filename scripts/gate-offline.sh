#!/usr/bin/env bash
# Run the committed project in a disposable Linux checkout.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
commit=$(git -C "$root" rev-parse --verify 'HEAD^{commit}')
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT

repository="$scratch/project.git"
git init --bare --quiet --template= "$repository"
git --git-dir="$repository" fetch --quiet --no-tags --depth=1 "$root" "$commit"

context="$scratch/build"
mkdir "$context"
git --git-dir="$repository" archive "$commit" scripts/gate-offline.Dockerfile pyproject.toml uv.lock README.md src |
    tar -xf - -C "$context"
docker build --iidfile "$scratch/image" -f "$context/scripts/gate-offline.Dockerfile" "$context"

# Pass the optional scale flag explicitly. The rest of the host environment stays out.
# Accept SIFTARK_SCALE as primary while forwarding legacy CLIP_SCALE read by tests/scale/conftest.py.
scale=0
if [[ ${SIFTARK_SCALE:-${CLIP_SCALE:-0}} == 1 ]]; then scale=1; fi

# Only Git content objects and their shallow boundary cross into the test container.
tar -cf - -C "$repository" objects shallow |
    docker run --rm -i --network=none --env "CLIP_SCALE=$scale" "$(cat "$scratch/image")" sh -ec '
        git init --quiet
        tar -xf - -C .git
        git checkout --quiet --force --detach "$1"
        test "$(git rev-parse HEAD)" = "$1"
        echo "Running make gate at $1"
        exec make gate
    ' sh "$commit"
