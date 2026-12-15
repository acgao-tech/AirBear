#!/bin/bash
#
# Builds the radiosonde decoder the package ships: radiosonde_auto_rx
# (https://github.com/projecthorus/radiosonde_auto_rx, GPL 3 or later), the Python program that scans 400 to 406 MHz
# for weather balloons and runs the right decoder for each, with its C decoders: rs1729's (rs41mod, dfm09mod,
# m10m20mod and the others, and dft_detect, GPL 3), fsk_demod from codec2 (LGPL 2.1) and the rest that upstream's
# auto_rx/build.sh collects. Debian doesn't package it, so AirBear brings its own.
#
# auto_rx-airbear.patch adds an exporter that sends every field of each frame to airbear-sonde over UDP, and takes out
# auto_rx's request to GitHub for the latest version. The decoders print auto_rx's version in every frame and auto_rx
# refuses frames from another version, so they're built from the same tree as the Python (the Makefile asks
# autorx.version for it).
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports, so the binaries also run on
# later ones; on 64-bit Pi OS for arm64. The decoders need only libm, and dft_detect libfftw3f (from Debian:
# libfftw3-single3), which makes the scan faster on a small Pi. It needs:
#
#   sudo apt install build-essential pkg-config libfftw3-dev python3
#
# The source is kept here, in out/radiosonde_auto_rx-<version>.tar.gz (the package vendors what it builds), and is
# published next to the package with auto_rx-airbear.patch and this script (the GPL asks for them). The program goes to
# out/<arch>/auto_rx/: the decoders, auto_rx.py, the autorx package with its web page's templates and static files,
# station.cfg.example (for reference: airbear-sonde writes its own station.cfg) and LICENSE.
#
set -euo pipefail
cd "$(dirname "$0")"

VERSION=1.9.0
SHA256=5d5e7ccc7a3a243dfa721b4e04b7d34855d36e82f5b19ca9524021d0fd1e1443
SOURCE="radiosonde_auto_rx-$VERSION.tar.gz"

# The build the package ships, out/arm64/auto_rx/, built by this script from the source above: build.py packages no
# other. Its checksum is of the folder's sha256sum listing (each file's checksum and path in it, in byte order of the
# paths). A new build is copied here with its checksum, which the script prints last, in place of this one.
ARM64_BINARY_SHA256=aea88aa95988168d6fc042058d8a982f3701828656d1cf7a22f2c79e18c77b03

# what upstream's auto_rx/build.sh moves into auto_rx/, from where make builds them
BINARIES="scan/dft_detect utils/fsk_demod imet/imet4iq c50/c50iq mk2a/mk2a1680mod demod/mod/rs41mod demod/mod/dfm09mod
  demod/mod/m10m20mod demod/mod/rs92mod demod/mod/lms6Xmod demod/mod/meisei100mod demod/mod/imet54mod
  demod/mod/mp3h1mod demod/mod/mts01mod demod/mod/cf06ht03mod demod/mod/iq_dec weathex/weathex301d
  dropsonde/rd94rd41drop"

arch=$(dpkg --print-architecture)
mkdir -p build "out/$arch"

if [ ! -f "out/$SOURCE" ]; then
  curl -fsSL -o "out/$SOURCE" "https://github.com/projecthorus/radiosonde_auto_rx/archive/refs/tags/v$VERSION.tar.gz"
fi
echo "$SHA256  out/$SOURCE" | sha256sum -c --quiet

tree="build/radiosonde_auto_rx-$VERSION"
rm -rf "$tree"
tar -xzf "out/$SOURCE" -C build
patch -s -d "$tree" -p1 < auto_rx-airbear.patch

built=$(cd "$tree/auto_rx" && python3 -m autorx.version)
[ "$built" = "$VERSION" ] || { echo "autorx.version says $built, not $VERSION" >&2; exit 1; }
pkg-config --exists fftw3f || { echo "libfftw3-dev isn't installed, so dft_detect would build without FFTW" >&2; exit 1; }

make -C "$tree" all >/dev/null

out="out/$arch/auto_rx"
rm -rf "$out"
mkdir -p "$out"
for binary in $BINARIES; do
  strip -o "$out/$(basename "$binary")" "$tree/$binary"
done
cp "$tree/auto_rx/auto_rx.py" "$tree/auto_rx/station.cfg.example" "$out/"
cp "$tree/LICENSE" "$out/"
cp -R "$tree/auto_rx/autorx" "$out/"
find "$out" -name __pycache__ -prune -exec rm -rf {} +
chmod 755 "$out"/*
chmod 644 "$out/station.cfg.example" "$out/LICENSE"

# the decoders print the version in every frame, and auto_rx checks it
for decoder in rs41mod dfm09mod m10m20mod lms6Xmod imet4iq; do
  grep -q "$VERSION" "$out/$decoder" || { echo "$out/$decoder doesn't carry version $VERSION" >&2; exit 1; }
done
ldd "$out/dft_detect" | grep -q fftw3f || { echo "$out/dft_detect isn't linked with FFTW" >&2; exit 1; }

listing=$(cd "$out" && find . -type f | sed 's|^\./||' | LC_ALL=C sort | tr '\n' '\0' | xargs -0 sha256sum)
checksum=$(echo "$listing" | sha256sum | cut -d' ' -f1)
echo "$out ($(find "$out" -type f | wc -l) files) ${arch^^}_BINARY_SHA256=$checksum"
