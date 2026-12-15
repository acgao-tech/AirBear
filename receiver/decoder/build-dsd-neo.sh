#!/bin/bash
#
# Builds the DMR decoder the package ships: dsd-neo (https://github.com/arancormonk/dsd-neo, GPL 3 or later, with the
# original DSD's ISC code, ezpwd's Reed-Solomon code, GPL 3 or later and LGPL 2.1 or later, Tiny AES, Unlicense,
# PFFFT, BSD-like, and Midnight Blue's TETRA_crypto, Apache 2.0). It demodulates DMR from its own RTL-SDR input and
# serves what it decodes on a JSON-lines API (airbear-dmr reads it, and its -Z dump for data packets). RTL-SDR input
# only: no SoapySDR, Airspy, terminal interface (ncurses) or sound (PulseAudio), and none of the optional extras
# (codec2 for M17 voice, libcurl for rdio uploads, expat for RadioReference imports), switched off so the binary is
# the same whatever else the build host has installed.
#
# The vocoder is in it. dsd-neo can't be built without mbelib-neo (it requires it at configure time), which decodes
# AMBE+2 voice, so build-mbelib-neo.sh builds that first (when it hasn't been built yet) and dsd-neo-static-mbelib.patch
# links its static library in, as libacars is linked into acarsdec and dumpvdl2: the package installs nothing of it,
# and no libmbe-neo.so goes on the system (Docs/DMR.md, section 4: the licence and the one AMBE+2 patent still in
# force, to 2028). dsd-neo sends the voice it decodes to airbear-dmr as UDP on 127.0.0.1 (-o udp; its sound output,
# above, isn't built), or nowhere with DMR_VOICE=no (-o null): Docs/DMR.md, section 9. librtlsdr, libsndfile and
# OpenSSL's libcrypto come from Debian (libssl3 in Debian 12, libssl3t64 in 13, the same library).
#
# dsd-neo fetches PFFFT and TETRA_crypto at configure time; here they come from out/, at the revisions and checksums
# dsd-neo pins in tools/ci-dependency-pins.env, and nothing is downloaded. DSD_ENABLE_NATIVE is off, as mbelib-neo's
# is, so the binary runs on any 64-bit Pi, not only the kind it was built on.
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports, so the binary also runs on
# later ones; on 64-bit Pi OS for arm64. It needs:
#
#   sudo apt install build-essential cmake ninja-build pkg-config librtlsdr-dev libusb-1.0-0-dev libsndfile1-dev \
#     libssl-dev
#
# The sources are kept here, in out/ (the package vendors what it builds): dsd-neo-<version>.tar.gz,
# pffft-<revision>.tar.gz and TETRA_crypto-<revision>.tar.gz, with mbelib-neo's. They're published next to the package,
# with the patch and this script (the GPL requires them). The binary goes to out/<arch>/dsd-neo. dsd-neo releases often;
# it's updated deliberately, and each update is built here and run through test/test-airbear-dmr.py's fixtures on the
# Pi. Paths under build/ are written into the binary relative to it (-ffile-prefix-map), not as the build host's.
#
set -euo pipefail
cd "$(dirname "$0")"

VERSION=2.11.4
SHA256=dde284aa130c175be435d7e1c61d12f240bdc834f6e817c9daa83c2942e34743
SOURCE="dsd-neo-$VERSION.tar.gz"

# The build the package ships, out/arm64/dsd-neo, built by this script from the sources above: build.py packages no
# other. A new build is copied here with its checksum, which the script prints last, in place of this one.
ARM64_BINARY_SHA256=42d8eac53835c67bd0e37fc1eee1091b02467f3afc3a6557d16adcf10a07421f

# the sources dsd-neo fetches itself, at the revisions it pins (build.py reads these too, to publish them)
PFFFT_REVISION=77a7ecda1f58f041168636c99be3e6e968d984d7
PFFFT_SHA256=4de67b1d528d48e52921c3a821d1cff9de2c4ff99ff7affcb67e2b9e47a88422
PFFFT_URL="https://codeload.github.com/arancormonk/pffft/tar.gz/$PFFFT_REVISION"
TETRA_CRYPTO_REVISION=defed030f6155ac70ff5d8bea97b348cb92ee1f6
TETRA_CRYPTO_SHA256=41043b60890297f87b5cfc9d3b2d06eec57fe89022ce676fe1ca393e00b814c0
TETRA_CRYPTO_URL="https://codeload.github.com/MidnightBlueLabs/TETRA_crypto/tar.gz/$TETRA_CRYPTO_REVISION"

# the version comes from the tarball, not from "git describe" in whatever repository this happens to sit in
export GIT_DIR=/nonexistent

arch=$(dpkg --print-architecture)
mkdir -p build "out/$arch"

# mbelib-neo, at the version its script builds (a new one is built when that changes)
MBELIB_VERSION=$(sed -n 's/^VERSION=//p' build-mbelib-neo.sh)
MBELIB="$PWD/build/mbelib-neo-$MBELIB_VERSION-$arch-install"
[ -f "$MBELIB/lib/libmbe-neo.a" ] || ./build-mbelib-neo.sh >/dev/null

fetch() {  # file, url, checksum
  if [ ! -f "out/$1" ]; then
    curl -fsSL -o "out/$1" "$2"
  fi
  echo "$3  out/$1" | sha256sum -c --quiet
}
fetch "$SOURCE" "https://github.com/arancormonk/dsd-neo/archive/refs/tags/v$VERSION.tar.gz" "$SHA256"
fetch "pffft-$PFFFT_REVISION.tar.gz" "$PFFFT_URL" "$PFFFT_SHA256"
fetch "TETRA_crypto-$TETRA_CRYPTO_REVISION.tar.gz" "$TETRA_CRYPTO_URL" "$TETRA_CRYPTO_SHA256"

rm -rf "build/dsd-neo-$VERSION" "build/dsd-neo-$VERSION-$arch" "build/pffft-$PFFFT_REVISION" \
  "build/TETRA_crypto-$TETRA_CRYPTO_REVISION"
tar -xzf "out/$SOURCE" -C build
tar -xzf "out/pffft-$PFFFT_REVISION.tar.gz" -C build
tar -xzf "out/TETRA_crypto-$TETRA_CRYPTO_REVISION.tar.gz" -C build
patch -s -d "build/dsd-neo-$VERSION" -p1 < dsd-neo-static-mbelib.patch

cmake -S "build/dsd-neo-$VERSION" -B "build/dsd-neo-$VERSION-$arch" -G Ninja -DCMAKE_BUILD_TYPE=Release \
  "-DCMAKE_C_FLAGS=-ffile-prefix-map=$PWD/build/=" "-DCMAKE_CXX_FLAGS=-ffile-prefix-map=$PWD/build/=" \
  -DCMAKE_PREFIX_PATH="$MBELIB" -DFETCHCONTENT_FULLY_DISCONNECTED=ON \
  -DFETCHCONTENT_SOURCE_DIR_DSD_PFFFT="$PWD/build/pffft-$PFFFT_REVISION" \
  -DFETCHCONTENT_SOURCE_DIR_DSD_TETRA_CRYPTO="$PWD/build/TETRA_crypto-$TETRA_CRYPTO_REVISION" \
  -DDSD_ENABLE_NATIVE=OFF -DDSD_WARNINGS_AS_ERRORS=OFF -DDSD_ENABLE_SOAPYSDR=OFF -DDSD_ENABLE_AIRSPY=OFF \
  -DDSD_ENABLE_TERMINAL_UI=OFF -DDSD_AUDIO_BACKEND=none -DDSD_REQUIRE_RTLSDR=ON -DBUILD_TESTING=OFF \
  -DCMAKE_DISABLE_FIND_PACKAGE_EXPAT=ON -DCMAKE_DISABLE_FIND_PACKAGE_CURL=ON -DCMAKE_DISABLE_FIND_PACKAGE_CODEC2=ON \
  > "build/dsd-neo-$VERSION-$arch.cmake.log"
grep -q "RTL-SDR backend enabled: ON (available: ON)" "build/dsd-neo-$VERSION-$arch.cmake.log"
grep -q "Audio backend: none" "build/dsd-neo-$VERSION-$arch.cmake.log"
cmake --build "build/dsd-neo-$VERSION-$arch" -j"$(nproc)" --target dsd-neo >/dev/null
strip -o "out/$arch/dsd-neo" "build/dsd-neo-$VERSION-$arch/apps/dsd-cli/dsd-neo"

# mbelib-neo is inside it, not beside it, and Debian has every library it loads
if ldd "out/$arch/dsd-neo" | grep -q -e libmbe-neo -e 'not found'; then
  echo "out/$arch/dsd-neo loads libmbe-neo or misses a library:" >&2
  ldd "out/$arch/dsd-neo" >&2
  exit 1
fi

# every segment aligned for 16 KB pages, which a Pi 5's kernel uses: a binary aligned for 4 KB ones doesn't load there
aligns=$(readelf -lW "out/$arch/dsd-neo" | awk '$1 == "LOAD" { print $NF }')
[ -n "$aligns" ] || { echo "readelf found no LOAD segments in out/$arch/dsd-neo" >&2; exit 1; }
for align in $aligns; do
  if (( align < 0x4000 )); then
    echo "out/$arch/dsd-neo has a segment aligned to $align, less than a Pi 5's 16 KB pages:" >&2
    readelf -lW "out/$arch/dsd-neo" >&2
    exit 1
  fi
done

# it runs (into a file: grep stopping early would leave it writing to a closed pipe)
"out/$arch/dsd-neo" -h > "build/dsd-neo-$VERSION-$arch.help" 2>&1
grep -m1 "Usage: dsd-neo" "build/dsd-neo-$VERSION-$arch.help"
echo "out/$arch/dsd-neo ${arch^^}_BINARY_SHA256=$(sha256sum "out/$arch/dsd-neo" | cut -d' ' -f1)"
