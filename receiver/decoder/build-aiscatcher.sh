#!/bin/bash
#
# Builds the AIS decoder the package ships: AIS-catcher (https://github.com/jvde-github/AIS-catcher, GPL 3) with
# RTL-SDR support and nothing else: no other radios, web viewer, databases, MQTT or NMEA 2000, so it needs nothing
# the package doesn't already depend on. One dongle decodes both AIS channels, 161.975 and 162.025 MHz.
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports, so the binary also runs on
# later ones; on 64-bit Pi OS for arm64, on 32-bit Pi OS for armhf. It needs:
#
#   sudo apt install build-essential cmake pkg-config librtlsdr-dev zlib1g-dev
#
# The source is kept here, in out/AIS-catcher-<version>.tar.gz (the package vendors what it builds), and has to be
# published next to the package, with this script (the GPL requires them). The binary goes to out/<arch>/AIS-catcher.
#
set -euo pipefail
cd "$(dirname "$0")"

VERSION=0.70
SHA256=e74af11d28c2a9739d4dc5de390ca208959171dd729585744864c65eafba85b7
SOURCE="AIS-catcher-$VERSION.tar.gz"

# The build the package ships, out/arm64/AIS-catcher, built by this script from the source above: build.py packages no
# other. A new build is copied here with its checksum, which the script prints last, in place of this one.
ARM64_BINARY_SHA256=32fa6362e22e7f5d0066f5f462ae7daece3fe181bfebbb5a739918f5fc6f7880

arch=$(dpkg --print-architecture)
mkdir -p build "out/$arch"

if [ ! -f "out/$SOURCE" ]; then
  curl -fsSL -o "out/$SOURCE" "https://github.com/jvde-github/AIS-catcher/archive/refs/tags/v$VERSION.tar.gz"
fi
echo "$SHA256  out/$SOURCE" | sha256sum -c --quiet

rm -rf "build/AIS-catcher-$VERSION" "build/AIS-catcher-$VERSION-$arch"
tar -xzf "out/$SOURCE" -C build

cmake -S "build/AIS-catcher-$VERSION" -B "build/AIS-catcher-$VERSION-$arch" -DCMAKE_BUILD_TYPE=Release \
  -DRTLSDR=ON -DZLIB=ON \
  -DAIRSPY=OFF -DAIRSPYHF=OFF -DHACKRF=OFF -DHYDRASDR=OFF -DSDRPLAY=OFF -DSOAPYSDR=OFF \
  -DSOXR=OFF -DSAMPLERATE=OFF -DZMQ=OFF -DPSQL=OFF -DSQLITE=OFF -DOPENSSL=OFF -DNMEA2000=OFF -DWEBVIEWER=OFF \
  >/dev/null
cmake --build "build/AIS-catcher-$VERSION-$arch" -j"$(nproc)" >/dev/null
strip -o "out/$arch/AIS-catcher" "build/AIS-catcher-$VERSION-$arch/AIS-catcher"

"out/$arch/AIS-catcher" -h 2>&1 | head -1
echo "out/$arch/AIS-catcher ${arch^^}_BINARY_SHA256=$(sha256sum "out/$arch/AIS-catcher" | cut -d' ' -f1)"
