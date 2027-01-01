#!/usr/bin/env bash
# No 'open', GUI or user profile. Compile the fixed Python-only branch of the observer.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
app=$1
receipt=$2
[[ "$app" == /*/Siftark.app && "$receipt" == /* && ! -e "$receipt" ]] || exit 2
codesign --verify --deep --strict "$app"
swiftc -D CLIPPER_PROBE -module-cache-path desktop-native/target/swift-cache \
  scripts/verify_offscreen.swift -o desktop-native/target/verify-clipper
exec desktop-native/target/verify-clipper "$app" "$receipt"
