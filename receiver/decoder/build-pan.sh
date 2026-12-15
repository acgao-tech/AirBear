#!/bin/bash
#
# Builds airbear-pan, the program airbear-spectrum runs. It opens the dongle, computes the spectrum and demodulates.
# The service is not useful without it, so the package installs this binary next to the service. It is AirBear's own
# code (pan/airbear-pan.c), not a third-party decoder. It links Debian's librtlsdr and libm; a build without librtlsdr
# is the Mac test build (pan/build-pan.sh) and is not this one.
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports, so the binary also runs on later
# ones; on 64-bit Pi OS for arm64. It needs:
#
#   sudo apt install build-essential pkg-config librtlsdr-dev
#
# The binary goes to out/<arch>/airbear-pan. pan/airbear-pan.c is published next to the package with this script.
# A new build is copied here with its checksum, which the script prints last, in place of the one below. build.py
# packages no other.
#
set -euo pipefail
cd "$(dirname "$0")"

# The build the package ships, out/arm64/airbear-pan. Filled in after the first Pi build; build.py refuses a binary
# whose checksum is not this line.
ARM64_BINARY_SHA256=5757341d7fb9e806abef6485fd67830c3b7431729c769242229edee74b2f3623

SRC="../pan/airbear-pan.c"
arch=$(dpkg --print-architecture)
mkdir -p build "out/$arch"

if ! pkg-config --exists librtlsdr; then
  echo "librtlsdr is not installed (sudo apt install librtlsdr-dev). The packaged airbear-pan links it." >&2
  exit 1
fi

# 16 KB pages: a Pi 5's kernel will not load a binary aligned for 4 KB.
cc -O2 -std=c11 -Wall -Wextra -pthread \
  -ffile-prefix-map="$(cd .. && pwd)"=. \
  -Wl,-z,max-page-size=0x4000 \
  -o "build/airbear-pan-$arch" "$SRC" $(pkg-config --cflags --libs librtlsdr) -lm
strip -o "out/$arch/airbear-pan" "build/airbear-pan-$arch"

if ldd "out/$arch/airbear-pan" | grep -q 'not found' || ! ldd "out/$arch/airbear-pan" | grep -q librtlsdr; then
  echo "out/$arch/airbear-pan does not link Debian's librtlsdr, or misses a library:" >&2
  ldd "out/$arch/airbear-pan" >&2
  exit 1
fi

aligns=$(readelf -lW "out/$arch/airbear-pan" | awk '$1 == "LOAD" { print $NF }')
[ -n "$aligns" ] || { echo "readelf found no LOAD segments in out/$arch/airbear-pan" >&2; exit 1; }
for align in $aligns; do
  if (( align < 0x4000 )); then
    echo "out/$arch/airbear-pan has a segment aligned to $align, less than a Pi 5's 16 KB pages:" >&2
    readelf -lW "out/$arch/airbear-pan" >&2
    exit 1
  fi
done

"out/$arch/airbear-pan" --help >/dev/null
echo "out/$arch/airbear-pan ${arch^^}_BINARY_SHA256=$(sha256sum "out/$arch/airbear-pan" | cut -d' ' -f1)"
