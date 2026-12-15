#!/bin/bash
#
# Builds mbelib-neo (https://github.com/arancormonk/mbelib-neo, GPL 2 or later, with the original mbelib's ISC code
# and PFFFT's BSD-like licence), the vocoder library dsd-neo decodes DMR voice with (AMBE+2), and which dsd-neo can't
# be built without. Debian doesn't package it (see Docs/DMR.md, section 4), so AirBear brings its own.
#
# It's built as a static library and linked into dsd-neo (build-dsd-neo.sh runs this when it hasn't been built yet),
# so the package installs nothing of it. The release's "source" asset is complete, with PFFFT inside (third_party/),
# so nothing is downloaded while it builds. It's built at -O2: GCC 12.2 on Raspberry Pi OS 12 crashes at mbelib-neo's
# own -O3 ("internal compiler error: in vect_transform_reduction", vectorising tone_detect_part in
# src/core/mbe_tone_detect.c), and newer compilers build the same at -O2. MBELIB_ENABLE_NATIVE is off, since a library
# tuned for the build host's CPU (a Pi 5's Cortex-A76) might not run on a Pi 4 or a Zero 2 W.
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports; on 64-bit Pi OS for arm64. It
# needs:
#
#   sudo apt install build-essential cmake ninja-build pkg-config
#
# The source is kept here, in out/mbelib-neo-<version>-source.tar.gz (the package vendors what it builds), and is
# published next to the package with the decoders', with this script. The library goes to
# build/mbelib-neo-<version>-<arch>-install/ with its headers and its CMake package, for dsd-neo's build to find (the
# version in the name, so a new one is never mistaken for the last). Paths under build/ are written into it relative to
# it (-ffile-prefix-map), not as the build host's.
#
set -euo pipefail
cd "$(dirname "$0")"

VERSION=2.6.2
SHA256=1bfb475057ea4adc66e4ec31cd98795ba616622fad48750b14c3b97be573e1ed
SOURCE="mbelib-neo-$VERSION-source.tar.gz"

# the version comes from the tarball, not from "git describe" in whatever repository this happens to sit in
export GIT_DIR=/nonexistent

arch=$(dpkg --print-architecture)
PREFIX="$PWD/build/mbelib-neo-$VERSION-$arch-install"
mkdir -p build

if [ ! -f "out/$SOURCE" ]; then
  curl -fsSL -o "out/$SOURCE" "https://github.com/arancormonk/mbelib-neo/releases/download/v$VERSION/$SOURCE"
fi
echo "$SHA256  out/$SOURCE" | sha256sum -c --quiet

rm -rf "build/mbelib-neo-$VERSION-source" "build/mbelib-neo-$VERSION-$arch" "$PREFIX"
tar -xzf "out/$SOURCE" -C build

cmake -S "build/mbelib-neo-$VERSION-source" -B "build/mbelib-neo-$VERSION-$arch" -G Ninja -DCMAKE_BUILD_TYPE=Release \
  "-DCMAKE_C_FLAGS=-ffile-prefix-map=$PWD/build/=" "-DCMAKE_C_FLAGS_RELEASE=-O2 -DNDEBUG" \
  -DCMAKE_INSTALL_PREFIX="$PREFIX" -DCMAKE_INSTALL_LIBDIR=lib \
  -DMBELIB_BUILD_TESTS=OFF -DMBELIB_BUILD_EXAMPLES=OFF -DMBELIB_ENABLE_NATIVE=OFF -DMBELIB_WARNINGS_AS_ERRORS=OFF \
  -DFETCHCONTENT_FULLY_DISCONNECTED=ON >/dev/null
cmake --build "build/mbelib-neo-$VERSION-$arch" -j"$(nproc)" >/dev/null
cmake --install "build/mbelib-neo-$VERSION-$arch" >/dev/null

# (the shared library stays in the prefix, since mbelib-neo's CMake package names it; dsd-neo, patched, links the
# static one)
if [ ! -f "$PREFIX/lib/libmbe-neo.a" ]; then
  echo "mbelib-neo's static library, $PREFIX/lib/libmbe-neo.a, wasn't built" >&2
  exit 1
fi
echo "$PREFIX/lib/libmbe-neo.a"
