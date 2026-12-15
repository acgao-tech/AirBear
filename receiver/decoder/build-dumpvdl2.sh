#!/bin/bash
#
# Builds the VDL Mode 2 decoder the package ships: dumpvdl2 (https://github.com/szpajder/dumpvdl2, GPL 3 or later),
# which decodes every layer VDL2 carries (AVLC, ACARS over AVLC, X.25, CLNP, COTP, ATN context management and CPDLC,
# link management) with libacars for what ACARS messages carry. RTL-SDR input only, and none of the optional outputs
# or databases: no ZeroMQ, StatsD, SQLite or binary format, so nothing it decodes can go anywhere but the UDP port
# the launcher gives it. One dongle, at 1.05 MS/s, decodes every VDL2 channel from 136.6 to 137 MHz.
#
# libacars is linked in statically (build-libacars.sh, which this runs first if it hasn't been run). GLib comes from
# Debian (libglib2.0-0 in Debian 12, libglib2.0-0t64 in 13, the same library), as do librtlsdr, zlib and jansson.
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports, so the binary also runs on
# later ones; on 64-bit Pi OS for arm64. It needs:
#
#   sudo apt install build-essential cmake pkg-config librtlsdr-dev libglib2.0-dev zlib1g-dev libjansson-dev
#
# The source is kept here, in out/dumpvdl2-<version>.tar.gz (the package vendors what it builds), and has to be
# published next to the package, with this script (the GPL requires them). The binary goes to out/<arch>/dumpvdl2.
# Paths under build/ are written into it relative to it (-ffile-prefix-map), not as the build host's.
#
set -euo pipefail
cd "$(dirname "$0")"

VERSION=2.7.0
SHA256=89f59e45e64e9fc3d2db4aba57ad4fff3ef17ff0a60a6371d1746efd01713e0f
SOURCE="dumpvdl2-$VERSION.tar.gz"

# The build the package ships, out/arm64/dumpvdl2, built by this script from the source above: build.py packages no
# other. A new build is copied here with its checksum, which the script prints last, in place of this one.
ARM64_BINARY_SHA256=618734945bbfad263de272ba345779bbebf27fd77767853f56fbf077618187e2

# the version comes from the tarball, not from "git describe" in whatever repository this happens to sit in
export GIT_DIR=/nonexistent

arch=$(dpkg --print-architecture)
mkdir -p build "out/$arch"

# libacars, at the version its script builds (a new one is built when that changes)
LIBACARS_VERSION=$(sed -n 's/^VERSION=//p' build-libacars.sh)
LIBACARS="$PWD/build/libacars-$LIBACARS_VERSION-$arch-install"
[ -f "$LIBACARS/lib/libacars-2.a" ] || ./build-libacars.sh >/dev/null
export PKG_CONFIG_PATH="$LIBACARS/lib/pkgconfig"

if [ ! -f "out/$SOURCE" ]; then
  curl -fsSL -o "out/$SOURCE" "https://github.com/szpajder/dumpvdl2/archive/refs/tags/v$VERSION.tar.gz"
fi
echo "$SHA256  out/$SOURCE" | sha256sum -c --quiet

rm -rf "build/dumpvdl2-$VERSION" "build/dumpvdl2-$VERSION-$arch"
tar -xzf "out/$SOURCE" -C build

cmake -S "build/dumpvdl2-$VERSION" -B "build/dumpvdl2-$VERSION-$arch" -DCMAKE_BUILD_TYPE=Release \
  "-DCMAKE_C_FLAGS=-ffile-prefix-map=$PWD/build/=" \
  -DRTLSDR=ON -DMIRISDR=OFF -DSDRPLAY=OFF -DSDRPLAY3=OFF -DSOAPYSDR=OFF \
  -DETSY_STATSD=OFF -DSQLITE=OFF -DZMQ=OFF -DRAW_BINARY_FORMAT=OFF -DPROFILING=OFF \
  > "build/dumpvdl2-$VERSION-$arch.cmake.log"
grep -q "librtsdr:.*enabled: TRUE" "build/dumpvdl2-$VERSION-$arch.cmake.log"
cmake --build "build/dumpvdl2-$VERSION-$arch" -j"$(nproc)" >/dev/null
strip -o "out/$arch/dumpvdl2" "build/dumpvdl2-$VERSION-$arch/src/dumpvdl2"

# libacars is inside it, not beside it
if ldd "out/$arch/dumpvdl2" | grep -q -e libacars -e 'not found'; then
  echo "out/$arch/dumpvdl2 loads libacars or misses a library:" >&2
  ldd "out/$arch/dumpvdl2" >&2
  exit 1
fi

"out/$arch/dumpvdl2" --version 2>&1 | head -1
echo "out/$arch/dumpvdl2 ${arch^^}_BINARY_SHA256=$(sha256sum "out/$arch/dumpvdl2" | cut -d' ' -f1)"
