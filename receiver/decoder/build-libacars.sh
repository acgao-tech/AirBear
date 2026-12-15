#!/bin/bash
#
# Builds libacars (https://github.com/szpajder/libacars, MIT), the library both datalink decoders use for what ACARS
# messages carry: ARINC 622 ADS-C and CPDLC, MIAM, media advisories, OHMA, and putting messages sent in several blocks
# back together. Debian doesn't package it, so AirBear brings its own.
#
# It's built as a static library and linked into acarsdec and dumpvdl2 (build-acarsdec.sh and build-dumpvdl2.sh run
# this when it hasn't been built yet), so the package installs nothing of it. Its own libraries come from Debian:
# zlib (zlib1g) for MIAM and OHMA's compressed messages and jansson (libjansson4) for OHMA's JSON, with the same
# names in Debian 12 and 13. libxml2 is left out: it only pretty-prints XML in the text output, which AirBear doesn't
# use, and Debian 12 and 13 ship different versions of it.
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports; on 64-bit Pi OS for arm64. It
# needs:
#
#   sudo apt install build-essential cmake pkg-config zlib1g-dev libjansson-dev
#
# The source is kept here, in out/libacars-<version>.tar.gz (the package vendors what it builds), and is published
# next to the package with the decoders', with this script. The library goes to build/libacars-<version>-<arch>-install/
# with its headers and a pkg-config file that names the libraries the static library needs, for the decoders' builds
# to find (the version in the name, so a new one is never mistaken for the last). Paths under build/ are written into
# it relative to it (-ffile-prefix-map), not as the build host's.
#
set -euo pipefail
cd "$(dirname "$0")"

VERSION=2.2.1
SHA256=94b1669ce73f085494fb768a02aab8ac0f4e52704759269b9c526637aa6db7d9
SOURCE="libacars-$VERSION.tar.gz"

# the version comes from the tarball, not from "git describe" in whatever repository this happens to sit in
export GIT_DIR=/nonexistent

arch=$(dpkg --print-architecture)
PREFIX="$PWD/build/libacars-$VERSION-$arch-install"
mkdir -p build

if [ ! -f "out/$SOURCE" ]; then
  curl -fsSL -o "out/$SOURCE" "https://github.com/szpajder/libacars/archive/refs/tags/v$VERSION.tar.gz"
fi
echo "$SHA256  out/$SOURCE" | sha256sum -c --quiet

rm -rf "build/libacars-$VERSION" "build/libacars-$VERSION-$arch" "$PREFIX"
tar -xzf "out/$SOURCE" -C build

cmake -S "build/libacars-$VERSION" -B "build/libacars-$VERSION-$arch" -DCMAKE_BUILD_TYPE=Release \
  "-DCMAKE_C_FLAGS=-ffile-prefix-map=$PWD/build/=" \
  -DCMAKE_INSTALL_PREFIX="$PREFIX" -DCMAKE_INSTALL_LIBDIR=lib -DZLIB=ON -DJANSSON=ON -DLIBXML2=OFF >/dev/null
cmake --build "build/libacars-$VERSION-$arch" -j"$(nproc)" >/dev/null
cmake --install "build/libacars-$VERSION-$arch" >/dev/null

# the static library in place of the shared one, and a pkg-config file that says what it needs
rm -f "$PREFIX"/lib/libacars-2.so*
cp "build/libacars-$VERSION-$arch/libacars/libacars-2.a" "$PREFIX/lib/"
cat > "$PREFIX/lib/pkgconfig/libacars-2.pc" <<EOF
prefix=$PREFIX
libdir=\${prefix}/lib
includedir=\${prefix}/include/libacars-2

Name: libacars
Description: ACARS message decoding library (static, for AirBear's decoders)
Version: $VERSION
Cflags: -I\${includedir}
Libs: -L\${libdir} -lacars-2 -lz -ljansson -lm
EOF

# both of its libraries found, or MIAM and OHMA wouldn't decode
grep -q '^#define WITH_ZLIB' "build/libacars-$VERSION-$arch/libacars/config.h"
grep -q '^#define WITH_JANSSON' "build/libacars-$VERSION-$arch/libacars/config.h"
echo "$PREFIX/lib/libacars-2.a"
