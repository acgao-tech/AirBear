#!/bin/bash
#
# Builds the UAT decoder the package ships: dump978-fa (https://github.com/flightaware/dump978, BSD 2-clause, with
# Phil Karn's Reed-Solomon library, LGPL 2, and nlohmann's json.hpp, MIT, compiled in). Only dump978-fa itself is
# built, not skyaware978 or faup978. Debian doesn't package it, so AirBear brings its own.
#
# It opens the dongle through SoapySDR, which comes from Debian (libsoapysdr0.8 and its RTL-SDR module, the same ABI
# in Debian 12 and 13). Boost is linked statically: Debian 12 and 13 ship different Boost libraries (1.74 and
# 1.83), so a binary linked to Debian 12's wouldn't start on 13. dump978-std-regex.patch replaces the one use of
# boost::regex with std::regex, since Boost.Regex's static archive would bring ICU with it.
#
# Run it on Raspberry Pi OS 12 (bookworm), the oldest release the package supports, so the binary also runs on
# later ones; on 64-bit Pi OS for arm64, on 32-bit Pi OS for armhf. It needs:
#
#   sudo apt install build-essential pkg-config libboost-dev libboost-program-options-dev \
#     libboost-filesystem-dev libsoapysdr-dev
#
# The source is kept here, in out/dump978-fa-<version>.tar.gz (the package vendors what it builds), and is
# published next to the package with the patch and this script (the LGPL part asks for it). The binary goes to
# out/<arch>/dump978-fa.
#
set -euo pipefail
cd "$(dirname "$0")"

VERSION=11.1
SHA256=2324823849b06c00658cc18364a6098efb44c54093b44c524b50343f72e30a1b
SOURCE="dump978-fa-$VERSION.tar.gz"

# The build the package ships, out/arm64/dump978-fa, built by this script from the source above: build.py packages no
# other. A new build is copied here with its checksum, which the script prints last, in place of this one.
ARM64_BINARY_SHA256=71c615dd1d15c0698d3a80c0d1b3a09293512ff60c5df1884c10dec2cd8ea8b4

arch=$(dpkg --print-architecture)
mkdir -p build "out/$arch"

if [ ! -f "out/$SOURCE" ]; then
  curl -fsSL -o "out/$SOURCE" "https://github.com/flightaware/dump978/archive/refs/tags/v$VERSION.tar.gz"
fi
echo "$SHA256  out/$SOURCE" | sha256sum -c --quiet

# the tarball unpacks to dump978-<version>, without the -fa
rm -rf "build/dump978-$VERSION"
tar -xzf "out/$SOURCE" -C build
patch -s -d "build/dump978-$VERSION" -p1 < dump978-std-regex.patch

# Boost static, everything else (SoapySDR, libstdc++, libc) from the system
make -C "build/dump978-$VERSION" -j"$(nproc)" dump978-fa VERSION="$VERSION" \
  LIBS="-Wl,-Bstatic -lboost_program_options -lboost_filesystem -Wl,-Bdynamic -lpthread -lstdc++ -lm" >/dev/null
strip -o "out/$arch/dump978-fa" "build/dump978-$VERSION/dump978-fa"

# no Boost left among the libraries it loads
if ldd "out/$arch/dump978-fa" | grep -q boost; then
  echo "out/$arch/dump978-fa still loads Boost:" >&2
  ldd "out/$arch/dump978-fa" >&2
  exit 1
fi

# (--version exits with 64, dump978's "don't restart" code)
"out/$arch/dump978-fa" --version 2>&1 | head -1 || true
echo "out/$arch/dump978-fa ${arch^^}_BINARY_SHA256=$(sha256sum "out/$arch/dump978-fa" | cut -d' ' -f1)"
