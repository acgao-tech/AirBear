# Context

`airbear-receiver` turns a Raspberry Pi with RTL-SDR dongles into a receiver for the AirBear app. People install
it with one command on 64-bit Raspberry Pi OS (Debian 12 or 13):

```sh
curl -fsSL https://acgao.com/content/files/airbear/dist/install.sh | sudo sh
```

and remove every trace of it with `sudo apt purge airbear-receiver && sudo apt autoremove`.

## Remote access

Receiver version 1.13.0 adds remote access through Cosmic and Headscale.
The Pi holds the account session. Each AirBear installation holds its own device key.

1. Connect AirBear to the receiver through Bluetooth or the local network.
2. Open the receiver in Sources. Enter its admin code if necessary.
3. Select **Enable Remote Access**. Complete Sign in with Apple in the browser.
4. AirBear authorizes this device and selects **Use Remote Access**.
5. Repeat the authorization for each additional device and receiver.

Switch **Use Remote Access** off to use the original local connection.
This switch remains available when the remote connection fails.
**Remove Access** closes that device's connections to this receiver.
Other receivers retain their own approvals.

`airbear-remote.service` runs as the `airbear` user. It uses a separate userspace node.
It preserves the Pi's existing Tailscale connection and system routes.
The service accepts remote connections on port 30101 inside its node.
It checks the signed Cosmic identity and a signature from the approved device key.
It then forwards the connection to one permitted receiver port on loopback.
Management changes still require the receiver's admin code.

Credentials and node state are in `/var/lib/airbear/remote`, with directory mode 0700.
The admin uses `/run/airbear/remote.sock`, with mode 0600.
Use `journalctl -u airbear-remote` to inspect a startup failure.

The package build uses Go 1.27.3. Go downloads that toolchain when necessary.
It builds the Linux executable from `remote/go.mod` and `remote/go.sum`.
It includes dependency notices and publishes `airbear-remote-source.tar.xz` with the package.
Run `go test ./...` in `remote` for the gateway and authorization tests.

Cosmic must register `airbear-receiver`, enable `remote.enabled` and `remote.sponsoredDevices`, and list `airbear-receiver` in `remote.hostApps`.
`remote/cosmic-enable.sql` contains these settings.
`remote/cosmic-apple.sql` records the Apple Services ID and public key identifiers.
The private Apple key belongs in the Worker secret `APPLE_KEY_airbear`.
Production and staging use separate copies of these records and secrets.

## What it does

| Feed | Port | Service | How |
|---|---|---|---|
| ADS-B (aircraft) | 30047 JSON, 30003 SBS | `airbear-adsb` | readsb, built with RTL-SDR support and shipped in the package; the app reads its JSON, and SBS stays for older versions of the app and other software |
| APRS (stations, objects, weather, messages) | 8001 KISS | `airbear-aprs` | rtl_fm into Direwolf, which hands every frame to `airbear-aprs` on a pseudo-terminal; it serves them to any number of clients, and the app decodes them |
| AIS (ships) | 5010 NMEA | `airbear-ais` | AIS-catcher, built with RTL-SDR support and shipped in the package; its community-hub sharing is off |
| ACARS (aircraft messages) | 15550 JSON lines | `airbear-acars` and `airbear-datalink` | acarsdec with libacars, built with RTL-SDR support and shipped in the package; it sends its JSON to `airbear-datalink` over UDP on 127.0.0.1, which serves it |
| VDL Mode 2 (aircraft messages) | 15555 JSON lines | `airbear-vdl2` and `airbear-datalink` | dumpvdl2 with libacars, built with RTL-SDR support and shipped in the package, every layer decoded; served the same way |
| UAT (978 MHz aircraft, United States) and FIS-B | 30979 JSON, 30978 raw | `airbear-uat` | dump978-fa, built with SoapySDR support and shipped in the package; the app reads its JSON for aircraft, and its raw frames for FIS-B, the weather, TFRs and NOTAMs in the ground stations' uplinks |
| Radiosondes (weather balloons) | 4030 JSON lines | `airbear-sonde` | radiosonde_auto_rx, built from source shipped in the package, with a small patch so that every field of each frame reaches the app; it scans 400 to 406 MHz or watches the frequencies set, and shares nothing with SondeHub unless a callsign is set |
| DMR radios (positions, calls, text messages) | 4410 JSON lines | `airbear-dmr` | dsd-neo, built from source with the mbelib-neo vocoder linked in and shipped in the package, on its own RTL-SDR input at `DMR_FREQUENCY`; `airbear-dmr` reads its API for calls and its dump for data packets, decodes the DM-32UV's position packet itself, and serves a line for each |
| DMR voice (the calls' voice) | 4411 JSON lines, both ways | `airbear-dmr` | dsd-neo decodes each call's voice to 8 kHz PCM and sends it to `airbear-dmr` over UDP on 127.0.0.1; `airbear-dmr` encodes it as IMA ADPCM and sends it live to the apps that ask, and keeps the last hour's calls in memory for those that ask for one |
| Spectrum (a window on one dongle) | 4420 JSON lines, both ways | `airbear-spectrum` | levels in dBFS across about 2 MHz, from `airbear-pan` on the spectrum dongle; the app asks it to tune, zoom and demodulate on the same port |
| Spectrum audio | 4421 JSON lines, both ways | `airbear-spectrum` | what that dongle is tuned to, as IMA ADPCM, only while an app has asked; a digital mode's voice comes from dsd-neo on a loopback, and an encrypted burst is not played |
| Remote ID (drones) | 3411 JSON lines | `airbear-rid` | the Pi's Bluetooth, plus a USB Wi-Fi adapter in monitor mode for drones that broadcast over Wi-Fi; it passes on every frame, and the app decodes them |
| GPS | 10110 NMEA | `airbear-gps` | finds a USB GPS itself, or reads gpsd if it's running |
| Managing the receiver | 30100 JSON lines | `airbear-admin`, and `airbear apply` for what needs root | the app chooses each dongle's job, listens for which antenna is on which, gives dongles serial numbers of their own, changes the settings each job needs, and restarts or shuts down the receiver; see Managing from the app below |
| Bluetooth LE | | `airbear-bridge` | the BLE bridge, which reaches only the ports above, with up to twenty streams a phone (four of them to the DMR voice port, and four to the spectrum audio port), and writes the app's requests to airbear-admin, the DMR voice port and the spectrum ports (`SEND`); it stops reading a stream while 8 KB of it waits to be handed to BlueZ, but BlueZ queues notifications without saying when they've gone, so a feed that brings more than the link carries backs up in bluetoothd, every other stream waiting behind it, not at the service |

- `airbear.target` starts them all. They run as the `airbear` system user, never root; the Remote ID service
  holds the two network capabilities raw Wi-Fi capture needs (`CAP_NET_ADMIN` to add and tune a monitor interface,
  `CAP_NET_RAW` to read it), and nothing else.
- `airbear status` shows how everything is doing. The app (Managing from the app, below) or `sudo airbear setup` on
  the Pi chooses what each dongle is for: setup asks (it listens for aircraft at 1090 MHz, UAT ground stations at 978
  MHz, VDL2 ground stations at 136.975 MHz, ACARS at 131.550 and 130.025 MHz and ships at 162 MHz on each to suggest),
  then the APRS frequency, the region whose ACARS and VDL2 channels to listen to (when a dongle is for either), the
  radiosonde frequencies (when a dongle is for sondes), the DMR frequency (when a dongle is for DMR), the Wi-Fi
  adapter for drones (when there's one that can) and the location.
- Each dongle serves one feed. Without setup, dongles are assigned automatically: by `/etc/airbear/airbear.conf`,
  then by what the app or setup chose (a dongle chosen to be a spare stays idle), then by serial numbers that say
  `ADSB`/`1090`, `UAT`/`978`, `VDL`/`136`, `ACARS`/`131`, `AIS`/`162`, `APRS`/`144`, `SONDE`/`BALLOON`/`403` or
  `DMR`/`441`/`440`, then by listening. A spare dongle goes to ADS-B, then APRS, then AIS, then ACARS, then VDL2 (the
  feeds heard everywhere), then UAT (which only the United States uses), then sondes, then DMR (heard only where
  someone has a DMR radio); a feed without a dongle waits for one. UAT, VDL2 and ACARS take a dongle by listening only
  when one clearly hears them (two dongles that both hear VDL2 have airband antennas: VDL2 takes the one that hears it
  best and ACARS the other), and sondes and DMR never by listening (a balloon is up a few hours a day, and a DMR radio
  is heard only while someone transmits), so their dongles come from the app or setup, a serial number or
  `airbear.conf`, or are the last one left. Upgrading from before 1.7.0, when UAT and sondes came before ACARS and
  VDL2, a dongle that had its role only by being the one left over keeps it (`airbear keep-spare-roles`, which the
  package runs once).
- Each dongle tunes a little off the frequency it's asked for, by its crystal's error: a few ppm for one with a TCXO,
  50 or more without (7 kHz at 144 MHz, which keeps APRS from being decoded at all). APRS, AIS, ACARS, VDL2, sondes and
  DMR measure their dongle's error the first time they use it (`rtl_test -p` for 75 seconds, against the Pi's clock, so
  only once it's synchronized), remember it by dongle in `/var/lib/airbear/corrections.json`, and give it to their
  decoders; ADS-B and UAT, a megahertz wide, don't need it. A dongle with a TCXO (Nooelec's NESDR SMArt and SMArTee,
  RTL-SDR Blog's V3 and V4, by the product name it reports) is neither measured nor corrected: it's within a ppm or
  two, and `rtl_test -p` can't do better than several ppm (on atc-pi2 it put a 0.5 ppm SMArt v5 at 12), so a
  correction would only detune it. The measurement is good enough for a generic dongle 50 ppm off at 144 MHz, not for
  70 cm, where a few ppm is a few kHz: buy dongles with a TCXO for anything narrowband. `FREQUENCY_CORRECTION=off` in
  `airbear.conf` corrects nothing, and deleting a dongle's entry measures it again.
- A dongle unplugged while APRS has it doesn't stop rtl_fm, which hangs; `airbear-aprs` watches the dongle's USB device
  and starts again, on whichever dongle has the APRS job by then.
- ACARS and VDL2 each need a dongle of their own and an airband antenna: acarsdec covers ACARS channels within about
  1.7 MHz of each other (`ACARS_FREQUENCIES`, North America's by default) and dumpvdl2 VDL2 channels within about
  1 MHz (`VDL2_FREQUENCIES`, 136.975 MHz and North America's ground stations), each at 40 dB of gain unless
  `ACARS_GAIN` or `VDL2_GAIN` says otherwise (automatic gain overloads near an airport). Neither decoder can serve
  TCP, so each sends its JSON to `airbear-datalink` on UDP 127.0.0.1:15550 or 15555, which passes every message on,
  as the decoder wrote it, to the TCP clients on the same port numbers (the ports acars_router serves, so ACARS Hub
  and other tools can read them too). Uplinks, empty messages, link management and ATN frames all go through; the
  app can hide them. Nothing goes to Airframes or anywhere else: the decoders' StatsD, MQTT and ZeroMQ outputs aren't
  used, or built.
- radiosonde_auto_rx finds its dongle by serial number, and the rtl-sdr tools it runs take a serial that reads as a
  number (`00000001`) for a dongle's position in USB order, so the sonde dongle needs a serial of its own: the app
  and setup offer to store one (`AIRBEARn`, with `rtl_eeprom`), and until then the Sonde feed waits and `airbear status`
  says why. auto_rx's own web page (the scan, the decoders, the telemetry) listens on 127.0.0.1:5000 only: `ssh -L
  5000:127.0.0.1:5000` to the Pi shows it at http://localhost:5000/. Nothing goes to SondeHub unless
  `SONDEHUB_CALLSIGN` is set in `airbear.conf`, which shares the receiver's location with what it hears.
- DMR (Digital Mobile Radio) is heard on one frequency, `DMR_FREQUENCY`: 441.000 MHz, the US national DMR simplex
  calling channel, unless the app or setup sets another from 136 to 174 or 400 to 480 MHz (a repeater's output, say).
  It decodes only within about 2 kHz of the channel, 4.5 ppm at 441 MHz, which `rtl_test -p` can't measure a generic
  dongle to, so it wants a dongle with a TCXO; the app and `airbear status` say so of any other (`needs-tcxo`). The
  feed is a JSON line for each position, call (as it starts and as it ends, with the talker alias when one comes),
  text message and data packet (Docs/DMR.md, section 6). A Baofeng DM-32UV sends its GPS as an NMEA sentence in a
  UDP packet that dsd-neo doesn't decode, so `airbear-dmr` decodes it from dsd-neo's dump of the packet, checking the
  data header's CRC and the packet's CRC-32, and accepts the radio's checksum, which is right only for `$GNRMC`.
  `DMR_GAIN=auto`, the default, starts the tuner at 20 dB and lowers it 6 dB, to 8 at the least, when a transmission
  clips the dongle by 20 % or more and nothing of it decodes, or two that clip that much come within ten minutes
  (a few percent decodes cleanly); after 15 minutes without the level too high, it climbs back a step at a time,
  but back to a gain that clipped that badly only after longer: 15 minutes, doubling each time it has to step down
  from there again, to 4 hours, and counted from the last clipping below it, so a radio heard every 20 minutes
  settles where it decodes. It changes the gain only between transmissions, since dsd-neo reopens the dongle to do
  it, takes a change as made once dsd-neo's API has accepted it, and remembers it, with that ceiling, by dongle;
  choosing auto again starts over. A handheld beside the antenna wants a fixed gain (3 dB). The calls' voice is on
  port 4411 (Docs/DMR.md, "As built (receiver 1.10.0)"): live, 100 ms a line, about 6.3 KB a second while someone
  talks, to an app that asks for it (it's off until one does), and a call at a time to one that asks; it's kept in
  memory only, never written to a file: the calls of the last hour, 32 MB at most (about two hours of speech), and
  ten minutes of any one call. The Pi's swap (on Pi OS 12, `/var/swap`, on the SD card) may still take some of it, as
  it may any program's memory: `airbear-dmr.service` has `MemorySwapMax=0`, but Raspberry Pi OS's kernel switches off
  by default the memory controller that would enforce it. The hour kept is lost whenever `airbear-dmr` starts again:
  a DMR setting changed from the app, or anything else it does that restarts the radio services (assigning dongles,
  listening for antennas, serial numbers, restarting the feeds), setup, dsd-neo exiting or going quiet, the dongle
  unplugged, an upgrade, or the receiver restarted. `DMR_VOICE=no` keeps voice off. AirBear never decrypts anything
  (an encrypted call has no voice), and looks nothing up on RadioID.
- Remote ID takes no dongle: it uses the Pi's Bluetooth, shared with the bridge, and a USB Wi-Fi adapter when
  there is one (`RID_WIFI_DEVICE`; `auto` takes one whose radio can listen in monitor mode and that's idle, neither
  carrying the Pi's network connection nor connected to another network; a named one is never taken if it carries
  the network connection). It adds a monitor interface, `airbear0`, on the adapter's radio and takes the adapter's
  own interface down while it listens, and up again when it stops. Setup asks about the adapter when it finds one.
- It advertises itself with Bonjour (`_airbear._tcp`, "AirBear on <hostname>"), which the app's Add Receiver lists,
  with each feed's port (`dmr=4410` and `dmrvoice=4411` among them) and `admin=30100`.
- The Bluetooth power-off request of apps before 1.8.0 creates `/run/airbear/poweroff`, which `airbear-poweroff.path`
  acts on. `ALLOW_SHUTDOWN=no` in `airbear.conf` refuses it, and the app's restarting and shutting down through
  airbear-admin too.

It changes nothing outside its own files, with two exceptions. An ADS-B or UAT decoder that's already running
(readsb, dump1090-fa, dump1090-mutability or dump978-fa) is switched off, since it would hold the dongle and its
ports, and switched back on when AirBear is removed. And when setup records a Wi-Fi adapter for Remote ID, it
writes `/etc/NetworkManager/conf.d/airbear-rid.conf`, which has NetworkManager leave that one adapter alone (by its
MAC address): on Pi OS 13, NetworkManager keeps a Wi-Fi P2P device on every adapter it manages, and the radio can't
be tuned while that's there. Setup removes the file when it no longer uses an adapter, and so does purging.

Debian 12 has no readsb and Debian 13's is built without RTL-SDR support, and neither has AIS-catcher, dump978-fa,
radiosonde_auto_rx, acarsdec, dumpvdl2, libacars, dsd-neo or mbelib-neo, so the package brings its own, built from source kept in this
repository (`decoder/out/*.tar.gz`). That makes the package specific to an architecture; only arm64 is built for now.
dump978-fa is linked with Boost statically, since Debian 12 and 13 ship different Boost libraries, and opens the
dongle through Debian's SoapySDR (see `decoder/build-dump978.sh`). radiosonde_auto_rx is Python with C decoders,
built from one tree (the decoders refuse to work with another version's Python); its Python packages (numpy,
requests, Flask, Flask-SocketIO, dateutil, semver) come from Debian, nothing from pip. libacars is linked into
acarsdec and dumpvdl2 statically, so nothing of it is installed; GLib, cJSON, zlib and jansson come from Debian
(`libglib2.0-0t64` on Debian 13 is `libglib2.0-0` on 12, and the package accepts either). dsd-neo can't be built
without mbelib-neo, the vocoder library that decodes DMR's AMBE+2 voice (Debian has none, for the patents: Docs/DMR.md,
section 4), so mbelib-neo is built too and linked into it statically (`decoder/dsd-neo-static-mbelib.patch`), with
PFFFT and TETRA_crypto, which dsd-neo would otherwise fetch while it builds, from `decoder/out/` at the revisions it
pins; libsndfile and OpenSSL's libcrypto come from Debian (`libssl3t64` on Debian 13, `libssl3` on 12). dsd-neo
releases often; AirBear updates it deliberately, for a reason, and runs the fixture tests through each new build.

## Managing from the app

`airbear-admin` serves the app on TCP port 30100, over the network and, through the bridge, over Bluetooth:
JSON, one object a line, as `Docs/Receiver-Management.md` (the contract with the app) describes. It sends the state
(each dongle with its serial, USB port, job and why it has it; each job with its dongle, service and how it's doing;
the problems to fix; the settings and the choices for them) when a client connects and whenever it changes, and takes
requests: `assign` (which dongle does what, or a spare; `unpin` sets airbear.conf's `<ROLE>_DONGLE` keys back to
`auto`), `settings`, `serials`, `listen` (every dongle at once, band by band, with the decoders the feeds use, about
2⅓ minutes, the feeds paused meanwhile; it suggests a job for each dongle and says which hears next to nothing),
`cancel`, `restart` and `shutdown`.

- **Access.** Anyone can read the state. Changing anything needs the receiver's admin code, eight characters of
  Crockford's base 32 kept in `/var/lib/airbear/admin.json` (0600, with the receiver's id): the first app to manage
  the receiver claims it and is given the code, and other devices are given it by the owner. `sudo airbear code`
  shows it and `sudo airbear code --reset` makes a new one and unclaims the receiver. A wrong code is answered after
  two seconds, five close the connection, and twenty in ten minutes refuse every code for ten minutes.
- **Root.** airbear-admin runs as the airbear user, which can list the dongles, listen, write serial numbers
  (`rtl_eeprom`) and reset a dongle's USB device (plugdev). For the rest it writes `/run/airbear/apply.json`, which
  `airbear-apply.path` sees; `airbear apply` (root) checks every part of the request against fixed lists, the
  airbear.conf keys the app may set (each value matching a pattern), the `<ROLE>_DONGLE` keys back to `auto`, the
  seven radio services and, with `ALLOW_SHUTDOWN=yes`, rebooting or powering off, then does it and writes
  `/run/airbear/apply-result.json`. Nothing in a request is passed to a shell.
- **Serial numbers.** Dongles that share one, and a sonde dongle whose serial is a number, can be given their own
  (`AIRBEARn`). Each one's USB device is reset so it reads the new serial without being replugged, and its remembered
  job moves to the new serial; a dongle that can't be reset keeps its job under its old one until it's replugged.
- **State.** `/var/lib/airbear/dongles.json` remembers each dongle's job and why, `listen.json` the last listen, and
  `/run/airbear/admin-status.json` whether the receiver is claimed, for `airbear status`.

`airbear-admin --simulate <scenario.json> --port <n> --state-dir <dir>` runs the same server on a Mac or anywhere
with Python 3, with the dongles, services, status files, listening and EEPROM writes taken from a scenario and changed
as requests are made, `airbear apply` run in the process with a stand-in systemctl, and admin.json, dongles.json and
airbear.conf kept in `<dir>`. `--listen-seconds` sets how long a whole listen takes (the scenario's `delay`
otherwise). The app's tests and screenshots use it:

```sh
python3 root/usr/lib/airbear/airbear-admin --simulate test/admin-scenarios/atc-pi2.json --port 30100 \
    --state-dir /tmp/airbear-admin --listen-seconds 10
```

The scenarios in `test/admin-scenarios/`: `atc-pi2.json` (atc-pi2's two dongles on 23 October 2026, APRS on the
one that hears next to nothing; not claimed), `fresh-three.json` (three dongles all serial 00000001, nothing chosen),
`sonde-numeric.json` (a sonde dongle whose serial is a number and has to be replugged for a new one; claimed, code
R3VW-9TQH) and `old-conf-pins.json` (airbear.conf pins ADS-B and switches AIS off, `ALLOW_SHUTDOWN=no`; claimed,
code 4HXN-PZ7C). Restarting the simulated receiver drops every connection and gives dongles waiting for a replug
their new serials; shutting it down ends the process. Setting `"unplugged": true` on a dongle in
`<dir>/hardware.json` while it runs takes it away, as unplugging it would.

## Files

- `root/` — the files as installed.
- `debian/` — the changelog (its top entry is the version) and the maintainer scripts.
- `decoder/build-readsb.sh`, `decoder/build-aiscatcher.sh`, `decoder/build-dump978.sh`, `decoder/build-autorx.sh`,
  `decoder/build-acarsdec.sh`, `decoder/build-dumpvdl2.sh` and `decoder/build-dsd-neo.sh` — build readsb,
  AIS-catcher, dump978-fa, radiosonde_auto_rx, acarsdec, dumpvdl2 and dsd-neo from the source tarballs in
  `decoder/out/`. `decoder/build-pan.sh` builds `airbear-pan` from `pan/airbear-pan.c` into
  `decoder/out/<arch>/airbear-pan`, linked against Debian's librtlsdr. `airbear-spectrum` runs that binary, and
  `build.py` does not package the service without it. `pan/build-pan.sh` is only the test build and may omit
  librtlsdr; the package never ships that one. `decoder/build-libacars.sh` builds the static libacars acarsdec and dumpvdl2 link in, and
  `decoder/build-mbelib-neo.sh` the static mbelib-neo dsd-neo links in (they run them themselves the first time).
  dsd-neo's are `dsd-neo-<version>.tar.gz`, `mbelib-neo-<version>-source.tar.gz`, `pffft-<revision>.tar.gz` and
  `TETRA_crypto-<revision>.tar.gz`, and `decoder/dsd-neo-static-mbelib.patch` makes it link mbelib-neo statically. `decoder/out/arm64/`
  holds the builds the package uses (`auto_rx/` is a folder: its decoders, its Python and its web page), and each
  decoder's script records the checksum of its build there (`ARM64_BINARY_SHA256`; for `auto_rx/`, of the folder's
  `sha256sum` listing). `decoder/dump978-std-regex.patch` is the one change made to dump978-fa's source, and
  `decoder/auto_rx-airbear.patch` AirBear's changes to radiosonde_auto_rx: an exporter that sends every field of each
  frame to `airbear-sonde`, and no request to GitHub for the latest version. `root/usr/lib/airbear/station.cfg.in` is
  auto_rx's example settings with placeholders that `airbear-sonde` fills from `airbear.conf`.
- `build.py` — builds `dist/` with only Python 3, on a Mac as well as a Pi. It packages only the decoder builds whose
  checksums their scripts record, and stops, before writing anything, at one that isn't (rebuilt, replaced or
  damaged). It builds only what `debian/changelog`'s top entry released: it stops, before writing anything, while
  `root/`, `debian/` (but the changelog), `build.py` or the decoder builds in `decoder/out/<arch>/` have changed since
  the commit that last changed the changelog, committed or not, unless the top entry is new and not yet committed (the
  release being built). `--allow-unreleased` builds anyway, for a package that won't be published; outside a git
  checkout it can't tell, and says so as it builds. It installs dsd-neo's licensing records (`COPYRIGHT`,
  `THIRD_PARTY.md`, `LICENSES/` and `legal/`) and mbelib-neo's (`LICENSES/` and `legal/`) from their tarballs in
  `/usr/share/doc/airbear-receiver/dsd-neo/` and `mbelib-neo/`, beside the copyright file.
- `install.sh` — the installer people run.
- `LICENSE` — the MIT License, for AirBear's own code here. The decoders, and AirBear's patches to them, and
  `station.cfg.in`, which comes from radiosonde_auto_rx, keep the decoders' licenses: see `root/usr/share/doc/airbear-receiver/copyright`.
- `test/clean-install-test.sh` — the install test below.
- `test/test-airbear-rid.py`: checks `airbear-rid`'s parsing and feed without radios (below).
- `test/test-airbear-sonde.py`: checks `airbear-sonde` and the radiosonde settings without a dongle (below).
- `test/test-airbear-aprs.py`: checks `airbear-aprs`'s KISS relay, its status and its command lines without a dongle, and on
  a Pi, the real Direwolf with packets `gen_packets` makes (below).
- `test/test-airbear-datalink.py`: checks `airbear-datalink`, the ACARS and VDL2 launchers, settings, roles and status
  without a dongle (below).
- `test/test-airbear-dmr.py`: checks `airbear-dmr`, the DMR packet code, the voice and the settings without a dongle
  or a radio, and on a Pi, the real dsd-neo with the I/Q fixtures (below); `test/fake-dsd-neo.py` stands in for
  dsd-neo on a Mac, its voice included, `test/dmr-fixtures/` holds the DM-32UV's recordings, the call's voice as
  dsd-neo decoded it and a sample of the voice port's lines (their `LICENSES.md` says how they were made) and
  `test/tools/dmr-iq-excerpt.py` cut the I/Q ones from the capture.
- `test/test-airbear-admin.py`: checks managing the receiver from the app without dongles or root (below);
  `test/admin-scenarios/` holds the simulated receivers it and the app's tests use.
- `test/receiver_testing.py`: what those tests share: the checks and their counts, free ports, starting a service in a
  process of its own on ports picked for it (again on others if one was taken in the meantime) and waiting for every
  one of its ports, a fake sysfs, and airbear apply with a stand-in systemctl.
- `deploy.sh` — installs this build on atc-pi2 (or `AIRBEAR_PI`), or with `check`, says whether it runs this build.
  `--allow-unreleased` first passes that on to `build.py`, to try changes on the Pi before they have an entry.
- `Setup-Guide.md` — install and uninstall directions for people setting up a receiver, for the blog.

## Releasing

1. Add an entry to the top of `debian/changelog`, for everything changed since the last (`build.py` names what it
   finds changed, and builds nothing else, until there's a new entry).
2. `./build.py`. `dist/` then holds everything to publish. Commit the entry with what it releases: from then on, a
   change to the package needs the next entry. A package built with `--allow-unreleased` carries a version a
   receiver may have already, where apt would call it the newest and install nothing: never publish one.
3. Test it (below).
4. Upload `dist/` to https://acgao.com/content/files/airbear/dist/: `install.sh`, `airbear-receiver_arm64.deb` and
   its `.sha256` (what install.sh downloads), the versioned copies, `readsb-<version>.tar.gz`,
   `AIS-catcher-<version>.tar.gz`, `dump978-fa-<version>.tar.gz`, `dump978-std-regex.patch`,
   `radiosonde_auto_rx-<version>.tar.gz`, `auto_rx-airbear.patch`, `acarsdec-<version>.tar.gz`,
   `dumpvdl2-<version>.tar.gz`, `libacars-<version>.tar.gz`, `dsd-neo-<version>.tar.gz`,
   `dsd-neo-static-mbelib.patch`, `mbelib-neo-<version>-source.tar.gz`, `pffft-<revision>.tar.gz`,
   `TETRA_crypto-<revision>.tar.gz` and the build scripts, `build-readsb.sh`, `build-aiscatcher.sh`,
   `build-dump978.sh`, `build-autorx.sh`, `build-acarsdec.sh`, `build-dumpvdl2.sh`, `build-libacars.sh`,
   `build-dsd-neo.sh`, `build-mbelib-neo.sh` and `build-pan.sh`, and `airbear-pan.c`. The GPL requires publishing readsb's, AIS-catcher's,
   radiosonde_auto_rx's (with AirBear's patch to it), acarsdec's, dumpvdl2's and dsd-neo's (with its patch,
   mbelib-neo's and the rest of what's linked in) source next to the package that contains their binaries, with the
   scripts that build them (the GPL counts the scripts that control the build as part of the source), and the LGPL
   asks the same for the Reed-Solomon libraries compiled into dump978-fa and dumpvdl2 (dump978-fa itself is
   BSD-licensed) and codec2's FSK demodulator in radiosonde_auto_rx. libacars is MIT-licensed, which asks nothing of
   the kind, but its source is published with the others' all the same.

To update a decoder, change `VERSION` and `SHA256` in its build script, put the new source tarball in
`decoder/out/` (the script downloads it if it's missing), run the script on 64-bit Raspberry Pi OS 12 (the oldest
supported, so the binary runs on later releases too), copy `out/arm64/<decoder>` here and set `ARM64_BINARY_SHA256`
in the script to the checksum it prints last: `build.py` packages no other build. dsd-neo's, mbelib-neo's,
libacars', acarsdec's and dumpvdl2's scripts write the paths of their sources into what they build relative to
`build/` (`-ffile-prefix-map`), not as the build host's, and `build-dsd-neo.sh` checks that every segment is aligned
for a Pi 5's 16 KB pages. The libraries are built into `build/<library>-<version>-<arch>-install/`, so a new version
is never mistaken for the last. A new libacars means running `build-libacars.sh` and then both datalink decoders'
scripts again. A new dsd-neo means the mbelib-neo
version, PFFFT and TETRA_crypto revisions it pins (its `tools/ci-dependency-pins.env`) in the two scripts too,
`dsd-neo-static-mbelib.patch` applying to its `CMakeLists.txt`, and `test/test-airbear-dmr.py` passing on the Pi with
the new binary, which runs the I/Q fixtures through it and so catches a change to the dump `airbear-dmr` reads; it's
28 MB a release, updated only for a reason. Commit the tarball: the
repository keeps the source of everything it ships. radiosonde_auto_rx's checksum covers the unmodified tarball;
`auto_rx-airbear.patch` must still apply to the new one (the build script stops if it doesn't), and its exporter's
wiring in `auto_rx.py` is worth reading again, since upstream moves things between releases.

## Testing

`test/clean-install-test.sh` checks the package as people install it, on clean copies of Raspberry Pi OS 12 and 13,
without a spare Pi. Copy `test/` and `dist/` to any 64-bit Pi and run `sudo test/clean-install-test.sh`. For each
release, it unpacks the official Raspberry Pi OS Lite image into a throwaway container, runs install.sh, checks the
user, services and decoders, reinstalls, purges, and checks that nothing was left behind. The Pi's own services keep
running, except its own `airbear-rid`, `airbear-sonde`, `airbear-dmr` and `airbear-datalink`, which pause so the
container's can show that they serve ports 3411, 4030, 4410, 4411, 15550 and 15555.

The containers don't get the Pi's hardware. To try the dongles, GPS and Bluetooth too, stop the Pi's own receiver
and Bluetooth (`systemctl mask --runtime bluetooth` keeps it from being restarted), and boot a container with
`--capability=CAP_NET_ADMIN --bind=/dev/bus/usb --bind=/dev/ttyUSB0 --property=DeviceAllow="char-usb_device rwm"
--property=DeviceAllow="char-ttyUSB rwm"` and `bluetooth.service` unmasked. The containers share the Pi's network,
so a USB Wi-Fi adapter plugged into the Pi is there too; add `--capability=CAP_NET_RAW` for Remote ID's raw socket.
Stop the Pi's own `airbear-rid` first, since both would want the adapter and port 3411.

`python3 -I test/test-airbear-rid.py` checks `airbear-rid` without radios, on a Mac as well as a Pi: the
Bluetooth frames of the app's Remote ID fixtures (`Tests/RemoteID/Fixtures/flight.jsonl`) as BlueZ delivers them,
its beacons as a monitor interface captures them (radiotap headers with every field before the signal, extended
present words and FCS flags) and its packs as NAN frames, each of which must come out as the line it was, plus
frames that aren't Remote ID, the raw socket's filter, the repeat rule, the drone count, the status line in each
state, the choice of Wi-Fi adapter and setup's NetworkManager file, the settings and the line server, and the repeat
rule and drone count by the monotonic clock with the receiver's set a day back and forward.

`python3 -I test/test-airbear-sonde.py` checks `airbear-sonde` without a dongle or a balloon, on a Mac as well as a
Pi: the `station.cfg` it writes for radiosonde_auto_rx from `station.cfg.in` and `airbear.conf` (on a Pi with the
package, read back by auto_rx's own config reader, which needs its Debian Python packages), frames from auto_rx's
UDP exporter passed on to TCP clients (one nested too deep for Python 3.11's json logged and dropped, the rest passed
on), auto_rx's task list read through answers that aren't HTTP or JSON, the status file and line, the serial number
rule and setup's renaming with simulated dongles (nothing is written to a dongle), the frequency question, and the
role order and hints.

`python3 -I test/test-airbear-datalink.py` checks the ACARS and VDL2 feeds without a dongle, on a Mac as well as a
Pi: messages from both decoders (lines from the app's fixtures, `Tests/ACARS/Fixtures/`) sent as datagrams through a
real `airbear-datalink` to TCP clients in order, garbage refused and counted, the status file and the status line in
each state, the launchers' command lines with every setting, the frequency and gain settings and an `airbear.conf`
from before 1.7.0, setup's region question, the role order and hints, listening with simulated dongles, and
`keep-spare-roles` on an upgrade. To check the decoders themselves against recordings rather than a dongle, dumpvdl2
reads IQ files (`dumpvdl2 --iq-file <file> --sample-format S16_LE --oversample 10 --centerfreq <Hz> <channel Hz>`;
its source has one, `test/vdl2_model_16b_1050kHz.wav`), and an acarsdec built with libsndfile reads the four-channel
recording in its source, `test.wav` (`--sndfile test.wav`).

`python3 -I test/test-airbear-aprs.py` checks the APRS feed without a dongle, on a Mac as well as a Pi: the KISS
frames Direwolf wrote for the app's fixtures (`Tests/APRSDepth/Fixtures/direwolf.kiss`) fed to `airbear-aprs`'s relay
in pieces that cut frames anywhere and served to eight clients, more than Direwolf's own port took, each getting every
frame whole; one FEND or two between frames, garbage and replies that aren't packets; TCP keepalive on every client;
the status file and line; `direwolf.conf` serving nothing on the network; the command lines; and the service's
start, which lists the dongles once (each listing runs `rtl_test`). On a Pi with the direwolf package, the real Direwolf decodes packets `gen_packets` makes onto its pseudo-terminal, and the relay serves
every one.

`python3 -I test/test-airbear-dmr.py` checks the DMR feed without a dongle or a radio, on a Mac as well as a Pi: the
packet code (the data header's and CSBKs' CRC-16s, the CRC-32 with each bit flipped, the compressed UDP/IP header's
three extended-header cases, IPv4 and UDP, the pad, NMEA RMC and GGA with the DM-32UV's `GN` checksum, ETSI text,
dsd-neo's own position text) against the four positions recorded so far, and what's refused or read with care (a
reserved compressed-header opcode, an IP fragment, a packet whose header says it's part of a message, a sentence cut
short, hemisphere letters on the wrong axis, 0, 0, a radio's date more than a day from the receiver's clock, UTF-16LE
and ASCII's bytes as text, pad counted past the end, dsd-neo's rows whose CRC failed and its positions with errors
over 200 km or not known, a text AirBear and dsd-neo both decoded sent once); the dump parser on both console fixtures,
with a packet dsd-neo's CRC refused, a dump cut short and a bad header, and on every layout of blocks (rate 1/2, 3/4
and 1, confirmed or not), whose corrupt positions and texts are refused, and with proprietary headers (MNIS,
encryption), which leave the packet its data header, and response headers, whose retry flags are no packet; the calls
from dsd-neo's API fixtures, a late talker alias included, and as dsd-neo shows calls ending (a call lost in a fade and
taken back up kept as one, a call's end waiting a second for that, a row for another call or without a source, a row
that leaves a field out); the clip guard; the receiver's clock set a day forward or back, which changes none of the
waits (the watchdog, a call's end, a recording, the hour kept, the clip guard), all on the monotonic clock; the voice (the IMA ADPCM encoder, code for code what Python 3.11's `audioop`
makes, each call given its voice from dsd-neo's two channels, the voice that comes before a call shows and after it
ends, each call its own voice as calls end and are taken back up, encrypted calls, two slots at once, a lone slot's
voice going to the slot the dump shows while a call on the other slot goes on or its end waits, voice waiting for its
call bounded, what's kept and for how long, with what each call costs besides its blocks counted, the voice port's
requests, slow and idle clients (a slow one's live audio dropped past its backlog, but never a call's end; a client's
socket holding 16 KB unsent at most, and a long recording still going out whole to a slow one), a client
asking faster than it's answered held to its own share of requests while others' go through and no one is let go, a
line taken a byte at a time let go, four clients from an address at most but the receiver's own (the Bluetooth
bridge's), a client turned away told why, a line nested too deep for Python 3.11's json giving its client's slot
back, a reader or writer that fails letting its client go, voice switched off or on with clients connected, each sent
the hello again and none left listening live to voice that's off); dsd-neo's UDP voice port taking only dsd-neo's
datagrams, and another port when another program has it; accept() failing on the voice port and the line server,
and a greeting that fails; a line from dsd-neo's API nested too deep dropped, the rest read; the service end to end
against `test/fake-dsd-neo.py` (two clients through a real line server, the greeting, the status file, the gain
stepping down when the dongle clips, the call's voice live and asked for, `DMR_VOICE=no`, the voice's UDP port taken
by another program, dsd-neo exiting, going quiet, its dongle unplugged, SIGTERM, also while the main loop holds its
event queue's lock, its clock set a day forward and back); its start on the DMR job's dongle, which lists the dongles
once (each listing runs `rtl_test`), and `DMR_VOICE` changed while it waited for the dongle, the voice clients that
came meanwhile sent the hello again; the request lines the admin and voice ports read; the settings, roles, state, status line and setup question; the
package's files; `build.py`'s refusal, in a temporary git repository, to build what `debian/changelog` hasn't
released (a change to `root/`, `debian/`, `build.py` or a decoder build, committed or not, a new file among them, until
a new entry; but not the README, `install.sh`, the build scripts or the tests); and `build.py`, run into a scratch
folder: only the decoder builds their scripts record are packaged
(a binary rebuilt since, a file changed in `auto_rx/` or a checksum not recorded stops it, and `build-autorx.sh`
prints the same checksum for a folder as `build.py` works out), dsd-neo's and mbelib-neo's licensing records are
installed, the copyright file quotes dsd-neo's notices word for word and names the PFFFT and TETRA_crypto revisions
published, and every build script and patch goes in `dist/`; and `build-dsd-neo.sh`'s check of the segments'
alignment, against a stand-in `readelf`. On a Pi (where `decoder/out/arm64/dsd-neo`, or the installed one, runs) it replays the I/Q fixtures
through the real dsd-neo: both positions centred and 1.5 kHz off either way, none 4 kHz off, the call through its API
with its voice (every sample as in the decoded fixture), and the same through the real `airbear-dmr` and its voice port.
The header has the commands that run `airbear-dmr` on a Mac with the stand-in, for the app's readers.

`python3 -I test/test-airbear-admin.py` checks managing the receiver without dongles or root, on a Mac as well as a
Pi: the protocol end to end against a real `airbear-admin --simulate` for each scenario (hello, the state, claiming,
the code and its limits, assigning, swapping and spares, pinned roles and unpinning, settings, listening with its
progress and cancelling it, serial numbers with and without a replug, restarting and shutting down, and what's
refused); accept() failing and a request nested too deep, in this process; `airbear apply`'s checks with a temporary
airbear.conf and a stand-in systemctl, a request that's a link to another file included; the bridge's `SEND` through
to airbear-admin, split as the app splits it, and refused to another device, and a stream's reader that fails ending
its stream; a stream the bridge's main loop hasn't got to held to 8 KB, its service finding its socket full while
another stream carries 2 MB, then every byte in order once it's got to; a stream closed while its reader waits, and a
request the service can't take closing its stream rather than holding the main loop; four voice streams a phone; and
the bridge's SIGTERM and SIGINT closing its streams and removing its status file; the suggestions from listening with
the counts atc-pi2 gave on 23 October 2026; each dongle's reason for its job; USB paths in librtlsdr's order from a
sysfs like atc-pi2's; the serial number moves; and the package's units, Bonjour record and changelog.
