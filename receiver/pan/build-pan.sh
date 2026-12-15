#!/bin/bash
# Build airbear-pan for the tests on a machine without a packaged decoder. librtlsdr is optional here: this Mac has
# none, and file input still has to run. The binary the package installs is a different build. decoder/build-pan.sh
# makes that one on Raspberry Pi OS, links librtlsdr, and build.py refuses any other.
set -euo pipefail
cd "$(dirname "$0")"

OUT="${1:-airbear-pan}"
SRC="airbear-pan.c"
CFLAGS=(-O2 -std=c11 -Wall -Wextra -pthread)
COMPILER="${CC:-cc}"

if pkg-config --exists librtlsdr 2>/dev/null; then
  # shellcheck disable=SC2046
  "$COMPILER" "${CFLAGS[@]}" -o "$OUT" "$SRC" $(pkg-config --cflags --libs librtlsdr) -lm
else
  "$COMPILER" "${CFLAGS[@]}" -DAIRBEAR_PAN_NO_RTL -o "$OUT" "$SRC" -lm
fi

echo "built $(cd "$(dirname "$OUT")" && pwd)/$(basename "$OUT")"
