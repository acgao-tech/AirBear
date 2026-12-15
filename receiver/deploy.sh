#!/usr/bin/env bash
#
# Builds the package and installs it on a Pi, or with "check", says whether the Pi runs exactly this build: the same
# version, the same files, and none of them changed since (settings in /etc/airbear excepted).
#
#   ./deploy.sh check
#   ./deploy.sh
#   ./deploy.sh --allow-unreleased [check]
#
# build.py builds only what debian/changelog's top entry released (its header says how it tells); --allow-unreleased
# passes it on, to try changes on the Pi before they have an entry. Such a package carries the last entry's version,
# so it's for a test receiver, not for publishing.
#
# AIRBEAR_PI overrides the ssh host (default atc-pi2).
#
set -euo pipefail
cd "$(dirname "$0")"

HOST="${AIRBEAR_PI:-atc-pi2}"
DEB=dist/airbear-receiver_arm64.deb

build=(python3 build.py)
if [[ "${1:-}" == "--allow-unreleased" ]]; then
  build+=(--allow-unreleased)
  shift
fi
"${build[@]}" >/dev/null

if [[ "${1:-}" == "check" ]]; then
  # this build's file checksums, from the package's own md5sums
  local_sums=$(python3 - "$DEB" <<'EOF'
import io, lzma, sys, tarfile
data = open(sys.argv[1], "rb").read()
pos = 8
while pos < len(data):
    name, size = data[pos:pos + 16].decode().strip(), int(data[pos + 48:pos + 58])
    if name == "control.tar.xz":
        with tarfile.open(fileobj=io.BytesIO(data[pos + 60:pos + 60 + size])) as t:
            print(t.extractfile("./md5sums").read().decode(), end="")
    pos += 60 + size + size % 2
EOF
)
  remote_sums=$(ssh "$HOST" "dpkg-query --control-show airbear-receiver md5sums 2>/dev/null" || true)
  changed=$(ssh "$HOST" "dpkg --verify airbear-receiver 2>&1 | grep -v ' c /etc/'" || true)

  if [[ -z "$remote_sums" ]]; then
    echo "$HOST doesn't have airbear-receiver installed."
    exit 1
  elif [[ "$local_sums" != "$remote_sums" ]]; then
    echo "$HOST runs a different build:"
    diff <(echo "$local_sums") <(echo "$remote_sums") | grep '^[<>]' | sed 's/^</  here:/; s/^>/  there:/'
    exit 1
  elif [[ -n "$changed" ]]; then
    echo "$HOST runs this build, but files have changed since:"
    echo "$changed"
    exit 1
  fi
  echo "$HOST runs this build."
  exit 0
fi

scp -q "$DEB" "$HOST:/tmp/airbear-receiver_arm64.deb"
ssh "$HOST" "set -e
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q --reinstall -o Dpkg::Options::=--force-confold \
    /tmp/airbear-receiver_arm64.deb >/dev/null
  rm -f /tmp/airbear-receiver_arm64.deb
  sleep 3
  airbear status"
