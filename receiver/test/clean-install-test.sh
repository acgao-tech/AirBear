#!/bin/bash
#
# Tests the package the way a person installs it, on clean copies of Raspberry Pi OS, without needing a spare Pi:
# for each release, it unpacks the official Raspberry Pi OS Lite image into a throwaway systemd-nspawn container,
# runs install.sh against the packages in ../dist, checks what was installed, reinstalls, then purges and checks
# that nothing is left behind.
#
#   sudo ./clean-install-test.sh [trixie|bookworm]...       (default: both)
#
# Run it on a Raspberry Pi with 64-bit Raspberry Pi OS. It needs systemd-container (installed for the run and
# removed again if it wasn't there) and about 10 GB in /var/tmp. The containers share the Pi's network but not its
# hardware, so the radio services only get as far as waiting for dongles; the Pi's own services keep running, except
# its own airbear-rid, airbear-sonde, airbear-dmr and airbear-datalink, if it has them, which pause for the run so the
# container's can show that they serve ports 3411, 4030, 4410, 4411, 15550 and 15555.
#
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
DIST="$HERE/../dist"
WORK=/var/tmp/airbear-test
IMAGES="https://downloads.raspberrypi.com"
declare -A LATEST=([trixie]=raspios_lite_arm64_latest [bookworm]=raspios_oldstable_lite_arm64_latest)

# Services in the image that would manage the Pi's network, Bluetooth, firewall, swap or clock (the container
# shares the Pi's network), only matter on a real first boot, or run apt in the background.
MASK="NetworkManager.service NetworkManager-wait-online.service wpa_supplicant.service ModemManager.service
  avahi-daemon.service avahi-daemon.socket hciuart.service bluetooth.service nftables.service
  cloud-init-main.service cloud-init-local.service cloud-init-network.service cloud-config.service
  cloud-final.service cloud-init-hotplugd.socket userconfig.service sshswitch.service regenerate_ssh_host_keys.service
  rpi-resize.service rpi-eeprom-update.service dphys-swapfile.service fake-hwclock.service systemd-timesyncd.service
  triggerhappy.service triggerhappy.socket ssh.service ssh.socket sshd.service keyboard-setup.service
  console-setup.service apparmor.service udisks2.service e2scrub_reap.service e2scrub_all.timer fstrim.timer
  apt-daily.timer apt-daily-upgrade.timer man-db.timer rpi-display-backlight.service systemd-pstore.service
  nfs-client.target"

# What a clean system and a purged one are compared on: everything but caches, logs and state that any package
# operation changes.
SNAPSHOT='find / -xdev \( -path /proc -o -path /sys -o -path /dev -o -path /run -o -path /tmp -o -path /root'
SNAPSHOT+=' -o -path /var/cache -o -path /var/lib/apt/lists -o -path /var/log -o -path /var/lib/systemd -o -path /var/tmp'
SNAPSHOT+=' -o -path /var/lib/dpkg -o -path /var/lib/ucf -o -path /var/backups \) -prune -o -printf "%p %u:%g %m\n" | sort'

[ "$(id -u)" -eq 0 ] || { echo "Run with sudo."; exit 1; }
ls "$DIST"/airbear-receiver_arm64.deb >/dev/null || { echo "Build the package first (../build.py)."; exit 1; }

added_nspawn=no
paused=()
for service in airbear-rid airbear-sonde airbear-dmr airbear-datalink; do
  if systemctl is-active -q "$service" 2>/dev/null; then
    systemctl stop "$service"
    paused+=("$service")
  fi
done
if ! command -v systemd-nspawn >/dev/null; then
  apt-get install -y -q systemd-container >/dev/null
  added_nspawn=yes
fi

mkdir -p "$WORK"
machines=()
cleanup() {
  for m in "${machines[@]}"; do
    machinectl terminate "$m" 2>/dev/null || true
    sleep 1
    rm -rf "/var/lib/machines/$m"
  done
  [ "$added_nspawn" = yes ] && apt-get purge -y -q systemd-container >/dev/null || true
  for service in "${paused[@]}"; do systemctl start "$service" || true; done
}
trap cleanup EXIT

# (systemd-run expands ${...} in the command itself, so commands here avoid it)
run() {
  systemd-run --quiet -M "$1" --wait --pipe --setenv=DEBIAN_FRONTEND=noninteractive \
    --setenv=PATH=/usr/sbin:/usr/bin:/sbin:/bin /bin/bash -c "$2"
}

rootfs() {
  local release=$1 tar="$WORK/$1-rootfs.tar"
  if [ ! -f "$tar" ]; then
    echo "Downloading Raspberry Pi OS Lite ($release)..." >&2
    curl -fsSL "$IMAGES/${LATEST[$release]}" | xz -d -T0 > "$WORK/$release.img"
    local loop mnt="$WORK/mnt"
    loop=$(losetup -f -P --show "$WORK/$release.img")
    mkdir -p "$mnt" && mount -o ro "${loop}p2" "$mnt"
    tar -C "$mnt" --numeric-owner --xattrs -cf "$tar" .
    umount "$mnt" && losetup -d "$loop" && rm -f "$WORK/$release.img"
  fi
  echo "$tar"
}

test_release() {
  local release=$1 m="airbear-test-$1" dir="/var/lib/machines/airbear-test-$1"
  echo "===== $release"
  machines+=("$m")
  rm -rf "$dir" && mkdir -p "$dir"
  tar -C "$dir" --numeric-owner --xattrs -xpf "$(rootfs "$release")"
  for unit in $MASK; do ln -sf /dev/null "$dir/etc/systemd/system/$unit"; done
  echo "$m" > "$dir/etc/hostname"
  mkdir -p "$dir/root/web" && cp "$DIST"/* "$dir/root/web/"

  systemd-run --quiet --unit="$m" --property=KillMode=mixed systemd-nspawn --boot --machine="$m" \
    --directory="$dir" --resolv-conf=copy-host --console=passive --notify-ready=yes
  for _ in $(seq 60); do
    case "$(run "$m" "systemctl is-system-running" 2>/dev/null || true)" in running|degraded) break ;; esac
    sleep 2
  done

  local fail=0
  check() { if run "$m" "$2" >/dev/null 2>&1; then echo "  ok    $1"; else echo "  FAIL  $1"; fail=1; fi; }

  # install.sh fetches the package from a web server in the container, as it would from the real site
  local url="http://127.0.0.1:$2"
  run "$m" "$SNAPSHOT > /root/clean.txt"
  run "$m" "cd /root/web && (python3 -m http.server $2 >/dev/null 2>&1 &) &&
    for i in \$(seq 40); do curl -fsS -o /root/install.sh $url/install.sh && break; sleep 0.5; done &&
    AIRBEAR_URL=$url sh /root/install.sh" > "$WORK/$release-install.log" 2>&1 \
    && echo "  ok    install.sh" || { echo "  FAIL  install.sh (see $WORK/$release-install.log)"; fail=1; }

  check "package installed" "dpkg -s airbear-receiver | grep -q '^Status: install ok installed'"
  check "airbear user in plugdev, dialout, bluetooth" "id -nG airbear | grep -qw plugdev && id -nG airbear | grep -qw dialout && id -nG airbear | grep -qw bluetooth"
  check "airbear.target enabled and active" "systemctl is-enabled -q airbear.target && systemctl is-active -q airbear.target"
  check "the ADS-B decoder runs here" "/usr/lib/airbear/readsb --help | grep -q 'RTL-SDR options'"
  check "readsb has the JSON port" "/usr/lib/airbear/readsb --help | grep -q net-json-port"
  check "the AIS decoder runs here" "/usr/lib/airbear/AIS-catcher -h 2>&1 | grep -qi 'ais-catcher'"
  # (this also proves libSoapySDR loads; its RTL-SDR module loads only when a dongle is opened)
  check "the UAT decoder runs here" "/usr/lib/airbear/dump978-fa --version 2>&1 | grep -q '^dump978-fa [0-9]'"
  check "the UAT decoder loads no Boost" "! ldd /usr/lib/airbear/dump978-fa | grep -q -e boost -e 'not found'"
  check "SoapySDR has its RTL-SDR module" "ls /usr/lib/*/SoapySDR/modules0.8/librtlsdrSupport.so"
  check "no other ADS-B or UAT decoder installed" "! dpkg -l readsb dump1090-mutability dump1090-fa dump978-fa 2>/dev/null | grep -q '^ii'"
  # radiosonde_auto_rx's decoders and its Python from Debian, one version (the decoders refuse another's)
  check "the radiosonde decoder runs here" "/usr/lib/airbear/auto_rx/rs41mod --help 2>&1 | grep -q 'options' && grep -q 1.9.0 /usr/lib/airbear/auto_rx/dfm09mod &&
    cd /usr/lib/airbear/auto_rx && [ \"\$(python3 -B -c 'import autorx, flask, flask_socketio, numpy, requests, dateutil, semver; print(autorx.__version__)')\" = 1.9.0 ]"
  check "the radiosonde scanner has FFTW" "ldd /usr/lib/airbear/auto_rx/dft_detect | grep -q fftw3f && ! ldd /usr/lib/airbear/auto_rx/dft_detect | grep -q 'not found'"
  # acarsdec and dumpvdl2 with libacars inside them, and GLib (libglib2.0-0t64 on Pi OS 13, libglib2.0-0 on 12), cJSON
  # and jansson from Debian
  check "the ACARS decoder runs here" "/usr/lib/airbear/acarsdec -h 2>&1 | grep -q '^Acarsdec 4' && /usr/lib/airbear/acarsdec -h 2>&1 | grep -q '(libacars 2'"
  check "the VDL2 decoder runs here" "/usr/lib/airbear/dumpvdl2 --version 2>&1 | grep -q '^dumpvdl2 2.*(libacars 2'"
  check "the datalink decoders load no libacars and miss no library" "! ldd /usr/lib/airbear/acarsdec /usr/lib/airbear/dumpvdl2 | grep -q -e libacars -e 'not found' &&
    ldd /usr/lib/airbear/dumpvdl2 | grep -q libglib-2.0 && ldd /usr/lib/airbear/acarsdec | grep -q libcjson"
  # dsd-neo with mbelib-neo inside it, and libsndfile and libcrypto (libssl3t64 on Pi OS 13, libssl3 on 12) from Debian
  check "the DMR decoder runs here" "/usr/lib/airbear/dsd-neo -h 2>&1 | grep -q 'Usage: dsd-neo'"
  check "the DMR decoder loads no libmbe-neo and misses no library" "! ldd /usr/lib/airbear/dsd-neo | grep -q -e libmbe-neo -e 'not found' &&
    ldd /usr/lib/airbear/dsd-neo | grep -q libsndfile && ldd /usr/lib/airbear/dsd-neo | grep -q libcrypto"
  sleep 10
  check "services waiting, not failing" "systemctl is-active -q airbear-adsb airbear-aprs airbear-ais airbear-acars airbear-vdl2 airbear-datalink airbear-uat airbear-sonde airbear-dmr airbear-rid airbear-gps"
  # the datalink ports are open whether or not a decoder has a dongle (shown with the owning process, since the
  # container shares the Pi's network)
  check "ACARS and VDL2 ports open" "ss -ltnpH 'sport = :15550' | grep -q airbear-datal && ss -ltnpH 'sport = :15555' | grep -q airbear-datal"
  check "airbear status lists ACARS and VDL2" "airbear status | grep -q 'ACARS .*active .*port 15550 ' && airbear status | grep -q 'VDL2 .*active .*port 15555 '"
  check "the Bluetooth bridge reaches ACARS and VDL2" "grep -q '^    15550, ' /usr/lib/airbear/airbear-bridge && grep -q '^    15555, ' /usr/lib/airbear/airbear-bridge"
  check "Bonjour advertises ACARS and VDL2" "grep -q 'acars=15550' /etc/avahi/services/airbear.service && grep -q 'vdl2=15555' /etc/avahi/services/airbear.service"
  check "airbear status lists UAT" "airbear status | grep -q 'UAT .*active .*port 30979 .*raw and FIS-B on 30978'"
  check "the Bluetooth bridge reaches FIS-B" "grep -q '^    30978, ' /usr/lib/airbear/airbear-bridge"
  check "Bonjour advertises FIS-B" "grep -q 'fisb=30978' /etc/avahi/services/airbear.service"
  # the container has no Bluetooth and no Wi-Fi adapter of its own; Remote ID waits for them with its port open
  # (shown with the owning process, since the container shares the Pi's network and the Pi may serve 3411 too)
  check "Remote ID port open" "ss -ltnpH 'sport = :3411' | grep -q airbear-rid"
  check "airbear status lists Remote ID waiting" "airbear status | grep -q 'Remote ID .*active .*port 3411 .*waiting for a Bluetooth adapter'"
  # (the container itself has no CAP_NET_ADMIN, sharing the Pi's network, so the service has only CAP_NET_RAW here)
  check "Remote ID has two capabilities and no others" "[ \"\$(systemctl show -P CapabilityBoundingSet airbear-rid)\" = 'cap_net_admin cap_net_raw' ] &&
    [ \"\$(systemctl show -P AmbientCapabilities airbear-rid)\" = 'cap_net_admin cap_net_raw' ] &&
    eff=\$(awk '/^CapEff/ {print \$2}' /proc/\$(systemctl show -P MainPID airbear-rid)/status) &&
    [ \$((0x\$eff)) -ne 0 ] && [ \$((0x\$eff & ~0x3000)) -eq 0 ]"
  check "iw installed with it" "dpkg -s iw | grep -q '^Status: install ok installed'"
  check "the Bluetooth bridge reaches Remote ID" "grep -q '^    3411, ' /usr/lib/airbear/airbear-bridge"
  check "Bonjour advertises Remote ID" "grep -q 'rid=3411' /etc/avahi/services/airbear.service"
  # the container has no dongle of its own; the sonde service waits for one with its port open, and nothing else
  # (auto_rx and its web page start once it has a dongle)
  check "Sonde port open" "ss -ltnpH 'sport = :4030' | grep -q airbear-sonde && ! ss -ltnH 'sport = :5000' | grep -q ."
  check "airbear status lists Sonde waiting" "airbear status | grep -q 'Sonde .*active .*port 4030 '"
  check "the Bluetooth bridge reaches Sonde" "grep -q '^    4030, ' /usr/lib/airbear/airbear-bridge"
  check "Bonjour advertises Sonde" "grep -q 'sonde=4030' /etc/avahi/services/airbear.service"
  # DMR waits for a dongle too, with its ports open (the feed and the voice), and dsd-neo doesn't start (nor its API
  # on 4412, nor its voice to 4413, which airbear-dmr takes only once it has a dongle)
  check "DMR port open" "ss -ltnpH 'sport = :4410' | grep -q airbear-dmr && ! ss -ltnH 'sport = :4412' | grep -q ."
  check "DMR voice port open" "ss -ltnpH 'sport = :4411' | grep -q airbear-dmr && ! ss -lunH 'sport = :4413' | grep -q ."
  check "airbear status lists DMR waiting" "airbear status | grep -q 'DMR .*active .*port 4410 .*waiting for a dongle, voice on 4411'"
  check "the Bluetooth bridge reaches DMR" "grep -q '^    4410, ' /usr/lib/airbear/airbear-bridge && grep -q '^    4411, ' /usr/lib/airbear/airbear-bridge"
  check "Bonjour advertises DMR" "grep -q 'dmr=4410' /etc/avahi/services/airbear.service && grep -q 'dmrvoice=4411' /etc/avahi/services/airbear.service"
  check "airbear status" "airbear status | grep -q 'AirBear receiver'"
  check "reinstall" "apt-get install -y -q --reinstall /root/web/airbear-receiver_arm64.deb && systemctl is-active -q airbear-gps"
  check "purge and autoremove" "apt-get purge -y -q airbear-receiver && apt-get autoremove --purge -y -q"
  check "no airbear user, group or units left" "! getent passwd airbear && ! getent group airbear && [ -z \"\$(systemctl list-unit-files 'airbear*' --no-legend)\" ]"

  # adding and removing a user leaves the standard backups of the user database; dependencies that something
  # already on the system recommends or suggests are kept by apt (PyGObject; and pyOpenSSL, with cryptography and cffi
  # on Pi OS 12, which Werkzeug, part of the radiosonde decoder's Flask, recommends, and which Pi OS's own
  # python3-requests and python3-urllib3 suggest)
  run "$m" "$SNAPSHOT > /root/purged.txt; diff /root/clean.txt /root/purged.txt" > "$WORK/$release-leftovers.txt" || true
  local left
  left=$(grep '^>' "$WORK/$release-leftovers.txt" | grep -vE '^> /etc/(passwd|group|shadow|gshadow)- |python3/dist-packages/(gi|pygtkcompat|PyGObject|OpenSSL|pyOpenSSL|cryptography|_cffi_backend)|/python3/dist/python3-cryptography|girepository|/doc/(gir1.2|libgirepository|python3-gi|python3-openssl|python3-cryptography|python3-cffi-backend)|lintian/overrides/libgirepository' || true)
  if [ -z "$left" ]; then echo "  ok    nothing left behind"; else echo "  FAIL  left behind:"; echo "$left" | head -20; fail=1; fi

  machinectl terminate "$m" 2>/dev/null || true
  return $fail
}

status=0
port=8101
for release in "${@:-trixie bookworm}"; do
  for r in $release; do
    test_release "$r" $port || status=1
    port=$((port + 1))
  done
done
exit $status
