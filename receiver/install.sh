#!/bin/sh
#
# Installs the AirBear receiver on a Raspberry Pi running Raspberry Pi OS (Debian 12 or 13):
#
#   curl -fsSL https://acgao.com/content/files/airbear/dist/install.sh | sudo sh
#
# It installs one package, airbear-receiver, and the radio software it needs from Raspberry Pi OS. Everything it
# adds belongs to that package, so this removes it all again:
#
#   sudo apt purge airbear-receiver && sudo apt autoremove
#
# AIRBEAR_URL changes where the package comes from.
#
set -eu

BASE_URL="${AIRBEAR_URL:-https://acgao.com/content/files/airbear/dist}"

# The site lets caches keep files for a year; a query string they haven't seen makes them fetch the current one.
FRESH="?t=$(date +%s)"

say() { printf '%s\n' "$*"; }
fail() { say "AirBear: $*" >&2; exit 1; }

download() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "$2" "$1"
  else
    fail "needs curl or wget to download the package"
  fi
}

[ "$(id -u)" -eq 0 ] || fail "run this with sudo:  curl -fsSL $BASE_URL/install.sh | sudo sh"
command -v apt-get >/dev/null 2>&1 || fail "this needs Raspberry Pi OS, or another Debian-based system"

arch=$(dpkg --print-architecture)
case "$arch" in
  arm64) ;;
  armhf) fail "this needs the 64-bit Raspberry Pi OS (on a Raspberry Pi 3, 4, 5 or Zero 2 W)" ;;
  *) fail "this needs a Raspberry Pi with the 64-bit Raspberry Pi OS (this is $arch)" ;;
esac
PACKAGE="airbear-receiver_$arch.deb"

. /etc/os-release
case "${VERSION_CODENAME:-}" in
  bookworm|trixie) ;;
  *) say "AirBear hasn't been tested on ${PRETTY_NAME:-this system}; trying anyway." ;;
esac

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
chmod 755 "$work"   # apt reads the package as its own user

say "Downloading the AirBear receiver..."
download "$BASE_URL/$PACKAGE$FRESH" "$work/$PACKAGE" || fail "couldn't download $BASE_URL/$PACKAGE"
download "$BASE_URL/$PACKAGE.sha256$FRESH" "$work/$PACKAGE.sha256" || fail "couldn't download the package's checksum"
expected=$(cut -d ' ' -f 1 "$work/$PACKAGE.sha256")
actual=$(sha256sum "$work/$PACKAGE" | cut -d ' ' -f 1)
[ "$expected" = "$actual" ] || fail "the download was damaged (its checksum doesn't match); try again"

say "Installing, with the radio software it needs from Raspberry Pi OS..."
apt-get update -q
DEBIAN_FRONTEND=noninteractive apt-get install -y -q -o Dpkg::Options::=--force-confold "$work/$PACKAGE"

say ""
# The dongles are set up in the AirBear app, on the receiver's page in Sources, which listens to find which antenna is
# on which; or here, by "airbear setup", for those who'd rather. Setup asks a few questions, so it needs the terminal
# (with "curl ... | sudo sh", the script is standard input).
if [ -r /dev/tty ] && [ -w /dev/tty ] && (: < /dev/tty) 2>/dev/null; then
  printf '%s' "Set up the dongles in the AirBear app, or here? [app/here] " > /dev/tty
  read -r answer < /dev/tty || answer=
  case "$answer" in
    h*|H*)
      airbear setup < /dev/tty > /dev/tty
      exit 0
      ;;
  esac
fi
airbear status
say ""
say "To set up the dongles: in AirBear, Sources, Add Receiver, then Set Up Dongles on the receiver's page."
say "(Or here: sudo airbear setup)"
