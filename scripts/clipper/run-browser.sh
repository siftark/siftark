#!/usr/bin/env bash
# No host mounts, user profile, graphical display, or external network.
# The application itself is never opened. Pass a fresh evidence directory.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
image=$(cat "${1:?Pass the image-ID file built by build-test-image.sh}")
[[ "$image" =~ ^sha256:[a-f0-9]{64}$ ]] || exit 2
out=${2:?Pass a fresh output directory}
mkdir "$out"
export COPYFILE_DISABLE=1
tar --exclude=__pycache__ --exclude='*.pyc' --exclude=.DS_Store -cf - \
  browser-extension src/siftark scripts/clipper/chromium_flow.py scripts/clipper/test_host.py \
  scripts/clipper/manual_flow.py scripts/clipper/enrolled_flow.py \
  | docker run --rm -i --network=none --cap-drop=ALL --security-opt=no-new-privileges \
    --shm-size=512m --pids-limit=320 --memory=2500m "$image" sh -ec '
      tar -xf -
      mkdir /tmp/result
      .venv/bin/python -IB -c "from siftark.service import init_library, default_config; init_library(default_config(\"/tmp/library\"))"
      code=0
      python -B scripts/clipper/chromium_flow.py >&2 || code=$?
      if test "$code" = 0; then
        .venv/bin/python -IB -c "from siftark.service import init_library, default_config; from siftark.desktop.bookmark_setup import prepare; init_library(default_config(\"/tmp/enrolled\")); prepare()"
        python -B scripts/clipper/chromium_flow.py --enrolled >&2 || code=$?
      fi
      if test "$code" = 0; then
        .venv/bin/python -IB -c "from siftark.service import init_library, default_config; init_library(default_config(\"/tmp/manual\"))"
        python -B scripts/clipper/chromium_flow.py --manual >&2 || code=$?
      fi
      tar -cf - -C /tmp/result .
      exit "$code"
    ' 2>"$out/test.log" | tar -xf - -C "$out"
