#!/bin/bash
#
# Builds the ADS-B decoder the package ships: readsb (https://github.com/wiedehopf/readsb, GPL 3 or later) with
# RTL-SDR support. Debian 12 has no readsb, and Debian 13's is built without RTL-SDR support, so AirBear brings its
# own.
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports, so the binary also runs on
# later ones; on 64-bit Pi OS for arm64, on 32-bit Pi OS for armhf. It needs:
#
#   sudo apt install build-essential pkg-config librtlsdr-dev libzstd-dev zlib1g-dev
#
# The binary goes to out/<arch>/readsb, and the source it was built from to out/readsb-<version>.tar.gz, which has
# to be published next to the package, with this script (the GPL requires them).
#
set -euo pipefail
cd "$(dirname "$0")"

VERSION=3.16.17
SHA256=6e06af15e24c3dc8311013ae4c782346ecc66ee1273636d410109b80009b64c0
SOURCE="readsb-$VERSION.tar.gz"

# The build the package ships, out/arm64/readsb, built by this script from the source above: build.py packages no
# other. A new build is copied here with its checksum, which the script prints last, in place of this one.
ARM64_BINARY_SHA256=a402194cc1b44a74ea490c46c04f79be274da2d4b789916cdac33f867a7dab06

arch=$(dpkg --print-architecture)
mkdir -p build "out/$arch"

if [ ! -f "out/$SOURCE" ]; then
  curl -fsSL -o "out/$SOURCE" "https://github.com/wiedehopf/readsb/archive/refs/tags/v$VERSION.tar.gz"
fi
echo "$SHA256  out/$SOURCE" | sha256sum -c --quiet

rm -rf "build/readsb-$VERSION"
tar -xzf "out/$SOURCE" -C build

# no ncurses (the interactive display isn't used), no CPU-specific tuning, so it runs on every Pi of this arch
make -C "build/readsb-$VERSION" -j"$(nproc)" RTLSDR=yes DISABLE_INTERACTIVE=yes READSB_VERSION="$VERSION" >/dev/null
strip -o "out/$arch/readsb" "build/readsb-$VERSION/readsb"

"out/$arch/readsb" --version 2>&1 | head -1
echo "out/$arch/readsb ${arch^^}_BINARY_SHA256=$(sha256sum "out/$arch/readsb" | cut -d' ' -f1)"
