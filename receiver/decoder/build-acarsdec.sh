#!/bin/bash
#
# Builds the ACARS decoder the package ships: acarsdec (https://github.com/f00b4r0/acarsdec, GPL 2; the continuation
# of Thierry Leconte's original, which is archived), with RTL-SDR input, JSON output and libacars for what the
# messages carry, and nothing else: no other radios, sound cards, sound files or MQTT, so it needs nothing the
# package doesn't depend on. One dongle decodes every ACARS channel within about 1.7 MHz of each other.
#
# libacars is linked in statically (build-libacars.sh, which this runs first if it hasn't been run). cJSON comes from
# Debian (libcjson1), as do librtlsdr, zlib and jansson.
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports, so the binary also runs on
# later ones; on 64-bit Pi OS for arm64. It needs:
#
#   sudo apt install build-essential cmake pkg-config librtlsdr-dev libcjson-dev zlib1g-dev libjansson-dev
#
# The source is kept here, in out/acarsdec-<version>.tar.gz (the package vendors what it builds), and has to be
# published next to the package, with this script (the GPL requires them). The binary goes to out/<arch>/acarsdec.
# Paths under build/ are written into it relative to it (-ffile-prefix-map), not as the build host's.
#
set -euo pipefail
cd "$(dirname "$0")"

VERSION=4.6
SHA256=b317ce10791cdf804116e91d09d4b34aac6bac8f8c40ff48f632ca01f2183128
SOURCE="acarsdec-$VERSION.tar.gz"

# The build the package ships, out/arm64/acarsdec, built by this script from the source above: build.py packages no
# other. A new build is copied here with its checksum, which the script prints last, in place of this one.
ARM64_BINARY_SHA256=b217fd7b2ebeee3e5a9e8976d8ba27cc218606fabebced1c0f1cce88657d6dd2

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
  curl -fsSL -o "out/$SOURCE" "https://github.com/f00b4r0/acarsdec/archive/refs/tags/v$VERSION.tar.gz"
fi
echo "$SHA256  out/$SOURCE" | sha256sum -c --quiet

rm -rf "build/acarsdec-$VERSION" "build/acarsdec-$VERSION-$arch"
tar -xzf "out/$SOURCE" -C build

# (no -march=native: the binary runs on every Pi from the 3 on)
cmake -S "build/acarsdec-$VERSION" -B "build/acarsdec-$VERSION-$arch" -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_FLAGS="-DVERSION=\\\"$VERSION\\\" -ffile-prefix-map=$PWD/build/=" \
  -DRTLSDR=ON -DCJSON=ON -DLIBACARS=ON \
  -DMQTT=OFF -DALSA=OFF -DSNDFILE=OFF -DAIRSPY=OFF -DSDRPLAY=OFF -DSOAPYSDR=OFF \
  > "build/acarsdec-$VERSION-$arch.cmake.log"
grep -q "Using libacars: YES" "build/acarsdec-$VERSION-$arch.cmake.log"
grep -q "Using librtlsdr: YES" "build/acarsdec-$VERSION-$arch.cmake.log"
cmake --build "build/acarsdec-$VERSION-$arch" -j"$(nproc)" >/dev/null
strip -o "out/$arch/acarsdec" "build/acarsdec-$VERSION-$arch/acarsdec"

# libacars is inside it, not beside it
if ldd "out/$arch/acarsdec" | grep -q -e libacars -e 'not found'; then
  echo "out/$arch/acarsdec loads libacars or misses a library:" >&2
  ldd "out/$arch/acarsdec" >&2
  exit 1
fi
# JSON output needs cJSON
ldd "out/$arch/acarsdec" | grep -q libcjson

# (-h prints the usage and exits with 1)
"out/$arch/acarsdec" -h 2>&1 | head -2 || true
echo "out/$arch/acarsdec ${arch^^}_BINARY_SHA256=$(sha256sum "out/$arch/acarsdec" | cut -d' ' -f1)"
