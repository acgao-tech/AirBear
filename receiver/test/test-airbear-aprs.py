#!/usr/bin/env python3
#
# Checks the APRS feed without a dongle: airbear-aprs's KISS relay and the APRS parts of airbear_receiver.py, on a Mac as
# well as a Pi, with the standard library only.
#
#   python3 -I test/test-airbear-aprs.py
#
# The KISS frames Direwolf wrote for the app's fixtures (Tests/APRSDepth/Fixtures/direwolf.kiss, when it's there) fed to
# the relay in pieces of every size and served to more clients than Direwolf's own port allowed, each getting every
# frame whole; frames split anywhere, one or two FENDs between them, garbage and replies that aren't packets; TCP
# keepalive on every client; the status file and line; the command lines; frequency correction (rtl_test -p's
# readings, measuring a dongle once and remembering it, renamed dongles, rtl_fm's and AIS-catcher's -p); and the
# service's start, listing the dongles once. On a Pi with
# Direwolf and gen_packets (the direwolf package), the real Direwolf decodes generated packets onto its terminal and
# the relay serves them.
#
import os
import select
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # (python3 -I leaves the test's directory off the path)
from receiver_testing import (CONF, LIB, RECEIVER, check, equal, fake_sysfs, finish, load, receiver,  # noqa: E402
                              unplug, wait_until)

DIREWOLF_CONF = os.path.join(LIB, "direwolf.conf")
FIXTURES = os.path.join(RECEIVER, "..", "..", "Tests", "APRSDepth", "Fixtures")

aprs = load("airbear-aprs")


def kiss(payload: bytes, command: int = 0x00) -> bytes:
    escaped = payload.replace(b"\xdb", b"\xdb\xdd").replace(b"\xc0", b"\xdb\xdc")
    return b"\xc0" + bytes([command]) + escaped + b"\xc0"


def fixture_frames() -> list:
    """Direwolf's KISS frames for the fixtures, each with its FENDs, or a few made here."""
    path = os.path.join(FIXTURES, "direwolf.kiss")
    if os.path.exists(path):
        with open(path, "rb") as f:
            data = f.read()
        frames = [b"\xc0" + part + b"\xc0" for part in data.split(b"\xc0") if part]
        if frames:
            return frames
    return [kiss(bytes(range(1, 40)) + bytes([n])) for n in range(50)]


class Collector:
    """Records what a relay's server sends, as a LineServer would send it."""

    def __init__(self):
        self.sent = []
        self.clients = set()

    def send_data(self, data):
        self.sent.append(data)

    def prune(self):
        pass


# MARK: - Relay

def test_relay_framing():
    frames = [kiss(b"one"), kiss(b"two\xc0with an escaped FEND"), kiss(b"three\xdb")]
    collector = Collector()
    relay = aprs.Relay(collector, started=1000)
    stream = b"".join(frames)
    for size in (1, 2, 3, 7, 64, len(stream)):
        collector.sent.clear()
        for i in range(0, len(stream), size):
            relay.feed(stream[i:i + size], now=1001)
        equal(collector.sent, frames, f"frames fed {size} bytes at a time come out whole")
    equal(relay.buffer, b"\xc0", "the last FEND waits, since it could open the next frame")

    collector.sent.clear()
    relay = aprs.Relay(collector, started=1000)
    single = b"\xc0\x00one\xc0\x00two\xc0"  # one FEND between frames, as KISS allows
    relay.feed(b"noise before" + single + b"\xc0\xc0" + kiss(b"three"), now=1001)
    equal(collector.sent, [b"\xc0\x00one\xc0", b"\xc0\x00two\xc0", kiss(b"three")],
          "one FEND or two between frames, empty frames and garbage before the first left out")

    collector.sent.clear()
    relay = aprs.Relay(collector, started=1000)
    relay.feed(kiss(b"\x05", command=0x06) + kiss(b"packet") + kiss(b"on port 1", command=0x10), now=1001)
    equal(len(collector.sent), 3, "a reply that isn't a packet goes through too (the app leaves it out)")
    equal(relay.total, 2, "but only data frames count as packets heard")

    relay = aprs.Relay(Collector(), started=1000)
    relay.feed(b"\xc0" + b"x" * (aprs.LONGEST_FRAME + 10), now=1001)
    equal(relay.buffer, b"", "a 'frame' longer than any AX.25 frame is dropped")
    relay.feed(kiss(b"after"), now=1002)
    equal(relay.total, 1, "and the next one comes through")


def test_relay_status():
    relay = aprs.Relay(Collector(), started=1000)
    equal(relay.status(1000), {"hour": 0, "total": 0, "last": None, "started": 1000, "clients": 0, "time": 1000},
          "nothing heard yet")
    for t in (500, 1200, 4000):
        relay.feed(kiss(b"packet"), now=t)
    status = relay.status(4200)
    equal((status["hour"], status["total"], status["last"]), (2, 3, 4000),
          "packets in the last hour (the one at 500 is more than an hour old), the total, and the last")


# MARK: - Serving

def test_serving():
    server = receiver.LineServer(0)
    port = server.listener.getsockname()[1]
    relay = aprs.Relay(server)
    # more clients than Direwolf's KISS port took (three), and one that has gone without a word stays harmless
    clients = [socket.create_connection(("127.0.0.1", port)) for _ in range(8)]
    wait_until(lambda: len(server.clients) == len(clients), timeout=3)
    equal(len(server.clients), len(clients), "eight clients connected")
    with server.lock:
        keepalive = [c.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0 for c in server.clients]
        idle_option = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
        idle = [c.getsockopt(socket.IPPROTO_TCP, idle_option) for c in server.clients] if idle_option else []
    check(all(keepalive), "every client's connection has TCP keepalive")
    check(all(value == receiver.KEEPALIVE_IDLE for value in idle), f"probing after {receiver.KEEPALIVE_IDLE} s idle")

    frames = fixture_frames()
    stream = b"".join(frames)
    for i in range(0, len(stream), 97):  # pieces that cut frames anywhere, as a terminal read can
        relay.feed(stream[i:i + 97], now=time.time())

    def received(conn, size):
        conn.settimeout(3)
        data = b""
        while len(data) < size:
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            data += chunk
        return data

    for n, conn in enumerate(clients):
        equal(received(conn, len(stream)), stream, f"client {n + 1} gets every frame, in order, byte for byte")
    equal(relay.total, len(frames), f"{len(frames)} packets counted")

    clients[0].close()
    wait_until(lambda: relay.status(time.time())["clients"] < len(clients))
    equal(relay.status(time.time())["clients"], len(clients) - 1, "a client that hangs up is let go")
    for conn in clients[1:]:
        conn.close()


# MARK: - Settings, status and commands

def test_settings_and_status():
    shipped = receiver.read_config(CONF)
    equal(shipped.get("APRS_FREQUENCY"), receiver.DEFAULTS["APRS_FREQUENCY"], "airbear.conf ships the default frequency")

    with open(DIREWOLF_CONF) as f:
        settings = [line.split() for line in f if line.strip() and not line.startswith("#")]
    check(["KISSPORT", "0"] in settings, "Direwolf serves nothing on the network itself")
    check(["AGWPORT", "0"] in settings, "nor AGW")
    check(["ADEVICE", "null", "null"] in settings, "and transmits nothing")

    tuner, decoder = aprs.commands("RTLAPRS1", "144.39M")
    equal(tuner, ["rtl_fm", "-d", "RTLAPRS1", "-f", "144.39M", "-"], "rtl_fm's command line")
    equal(decoder, ["direwolf", "-c", "/usr/lib/airbear/direwolf.conf", "-t", "0", "-r", "24000", "-D", "1", "-p", "-"],
          "Direwolf's: audio on standard input, KISS on a terminal")
    equal(aprs.terminal_path("Virtual KISS TNC is available on /dev/pts/3"), "/dev/pts/3", "the terminal Direwolf names")
    equal(aprs.terminal_path("Created symlink /tmp/kisstnc -> /dev/pts/3"), None, "not the symlink line")

    d = receiver.aprs_detail
    config = receiver.DEFAULTS
    equal(d(None, config), "on 144.390 MHz", "starting: the frequency")
    equal(d({"hour": 37, "last": 990, "started": 100, "time": 1000}, config), "on 144.390 MHz, 37 packets in the last hour",
          "packets in the last hour")
    equal(d({"hour": 1, "last": 990, "started": 100, "time": 1000}, config), "on 144.390 MHz, 1 packet in the last hour",
          "one packet")
    equal(d({"hour": 0, "last": 1000 - 3 * 3600, "started": 100, "time": 1000}, dict(config, APRS_FREQUENCY="144.8M")),
          "on 144.800 MHz, last packet 3 h ago", "Europe's frequency, and when the last one came")
    equal(d({"hour": 0, "last": None, "started": 1000 - 6 * 86400, "time": 1000}, config),
          "on 144.390 MHz, nothing heard in 6 days", "nothing heard since the service started")
    equal(d({"hour": 0, "last": None, "started": 994, "time": 1000}, config), "on 144.390 MHz, nothing heard yet",
          "just started: nothing heard yet, not \"nothing heard in 6 s\"")
    equal(d({"hour": 0, "last": None, "started": 900, "time": 1000}, config), "on 144.390 MHz, nothing heard in 1 min",
          "after a minute, how long")
    equal(d(None, dict(config, APRS_FREQUENCY="weird")), "on weird", "a frequency as written when it isn't a number")
    equal(receiver.age_text(47 * 3600), "47 h", "hours under two days")
    equal(receiver.age_text(3 * 86400 + 5), "3 days", "days after that")


# MARK: - Frequency correction

# rtl_test -p on atc-pi2's RTLADSB1, 23 October 2026 (it reports every ten seconds)
RTL_TEST_P = """Found 2 device(s):
  0:  Realtek, RTL2838UHIDIR, SN: RTLADSB1
Using device 0: Generic RTL2832U OEM
Reporting PPM error measurement every 10 seconds...
real sample rate: 2048135 current PPM: 66 cumulative PPM: 51
real sample rate: 2048091 current PPM: 44 cumulative PPM: 49
real sample rate: 2048084 current PPM: 41 cumulative PPM: 47
real sample rate: 2048107 current PPM: 52 cumulative PPM: 48
real sample rate: 2048116 current PPM: 57 cumulative PPM: 50
real sample rate: 2048120 current PPM: 59 cumulative PPM: 51
Signal caught, exiting!
"""


def test_correction():
    r = receiver.correction_reading
    equal(r(RTL_TEST_P), 51, "the error rtl_test -p arrived at: its last cumulative reading")
    equal(r(RTL_TEST_P.replace("PPM: 5", "PPM: -5").replace("PPM: 4", "PPM: -4")), -51, "a dongle off the other way")
    equal(r("\n".join(RTL_TEST_P.splitlines()[:6])), None, "two readings are too few to trust")
    equal(r("usb_claim_interface error -6\nFailed to open rtlsdr device #0."), None, "a dongle that couldn't be opened")
    equal(r(RTL_TEST_P.replace("cumulative PPM: 51", "cumulative PPM: 9000")), None, "an impossible error")

    tuner, _ = aprs.commands("RTLADSB1", "144.39M", 50)
    equal(tuner, ["rtl_fm", "-d", "RTLADSB1", "-p", "50", "-f", "144.39M", "-"], "rtl_fm corrected for 50 ppm")
    equal(aprs.commands("RTLADSB1", "144.39M", 0)[0], ["rtl_fm", "-d", "RTLADSB1", "-f", "144.39M", "-"],
          "and given nothing when there's nothing to correct")

    D = receiver.Dongle
    pi = [D(0, "Realtek, RTL2838UHIDIR", "RTLADSB1"), D(1, "Realtek, RTL2838UHIDIR", "RTLAPRS1")]
    saved = (receiver.CORRECTIONS_PATH, receiver.list_dongles, receiver.clock_synchronized, receiver.log)
    with tempfile.TemporaryDirectory() as tmp:
        receiver.CORRECTIONS_PATH = os.path.join(tmp, "corrections.json")
        receiver.list_dongles = lambda: pi
        receiver.log = lambda message: None
        synchronized = [True]
        receiver.clock_synchronized = lambda: synchronized[0]
        measured = []

        def measure(dongle):
            measured.append(dongle.serial)
            return 50 if dongle.serial == "RTLADSB1" else None

        config = dict(receiver.DEFAULTS, APRS_DONGLE="RTLADSB1", ADSB_DONGLE="RTLAPRS1")
        f = receiver.correction_for
        equal(f("adsb", config, measure), 0, "ADS-B's wide signals aren't corrected")
        synchronized[0] = False
        equal((f("aprs", config, measure), measured), (0, []), "nothing measured while the clock isn't synchronized")
        synchronized[0] = True
        equal((f("aprs", config, measure, now=1000), measured), (50, ["RTLADSB1"]),
              "measured the first time a dongle is used")
        equal(receiver.corrections(), {"RTLADSB1": {"ppm": 50, "measured": 1000}}, "and remembered by dongle")
        equal((f("aprs", config, measure), measured), (50, ["RTLADSB1"]), "and not measured again")
        equal(f("aprs", dict(config, FREQUENCY_CORRECTION="off"), measure), 0, "FREQUENCY_CORRECTION=off")
        config = dict(config, APRS_DONGLE="RTLAPRS1", ADSB_DONGLE="RTLADSB1")
        equal((f("aprs", config, measure), measured[-1]), (0, "RTLAPRS1"), "a dongle that couldn't be measured")
        equal(receiver.known_correction("RTLAPRS1"), None, "isn't remembered, so the next start tries again")

        receiver.remember_correction("#1", -7, now=2000)
        receiver.move_corrections({"RTLADSB1": "AIRBEAR1", "#1": "AIRBEAR2"}, pending=True)
        equal(sorted(receiver.corrections()), ["#1", "AIRBEAR1", "AIRBEAR2", "RTLADSB1"],
              "renamed dongles keep their errors, under their old keys too until they're replugged")
        receiver.move_corrections({"RTLADSB1": "AIRBEAR1", "#1": "AIRBEAR2"})
        equal(receiver.corrections(), {"AIRBEAR1": {"ppm": 50, "measured": 1000}, "AIRBEAR2": {"ppm": -7, "measured": 2000}},
              "and only under their new ones once they are")

        # atc-pi2 since 30 October: a Nooelec SMArt v5 for APRS, which rtl_test -p had put at 7 ppm
        nooelec = [D(0, "Nooelec, NESDR SMArt v5", "12345678"), D(1, "Realtek, RTL2838UHIDIR", "RTLAPRS1")]
        receiver.list_dongles = lambda: nooelec
        receiver.remember_correction("12345678", 7, now=3000)
        measured.clear()
        config = dict(receiver.DEFAULTS, APRS_DONGLE="12345678", ADSB_DONGLE="RTLAPRS1")
        equal((f("aprs", config, measure), measured), (0, []), "a dongle with a TCXO is neither measured nor corrected")
        check(receiver.has_tcxo(D(0, "RTLSDRBlog, Blog V3", "00000001")), "the RTL-SDR Blog V3 has a TCXO")
        check(receiver.has_tcxo(D(0, "Nooelec, NESDR SMArTee XTR", "1")), "so does Nooelec's SMArTee")
        check(not receiver.has_tcxo(D(0, "Realtek, RTL2838UHIDIR", "RTLADSB1")), "a generic dongle hasn't")
        check(not receiver.has_tcxo(D(0, "Nooelec, NESDR Mini 2+", "1")), "nor has Nooelec's Mini")
        a = receiver.applied_correction
        equal(a(nooelec[0], nooelec, config), 0, "applied: none for the TCXO dongle, whatever was measured")
        renamed = [D(0, "Realtek, RTL2838UHIDIR", "AIRBEAR1")]
        equal(a(renamed[0], renamed, config), 50, "applied: the measurement for a generic one (RTLADSB1's, renamed)")
        equal(a(nooelec[1], nooelec, config), None, "applied: nothing yet for one not measured")
        equal(a(renamed[0], renamed, dict(config, FREQUENCY_CORRECTION="off")), None,
              "applied: nothing when it's switched off")

        # a service that has just waited for its dongle hands it on, and the dongles aren't listed again (rtl_test)
        listed = []
        receiver.list_dongles = lambda: listed.append(True) or nooelec
        equal((f("aprs", config, measure, found=(renamed[0], renamed)), listed), (50, []),
              "the dongle found: its correction, with no rtl_test")
        equal((f("aprs", config, measure, found=(nooelec[0], nooelec)), listed), (0, []), "none for its TCXO dongle")
        equal((f("aprs", config, measure), len(listed)), (0, 1), "without it, the dongles are listed")
        equal((f("aprs", dict(config, FREQUENCY_CORRECTION="off"), measure), len(listed)), (0, 1),
              "but not when FREQUENCY_CORRECTION=off")
    receiver.CORRECTIONS_PATH, receiver.list_dongles, receiver.clock_synchronized, receiver.log = saved


def test_start():
    """airbear-aprs as it starts, with stand-ins for the dongles and rtl_fm: the dongles listed once, by the wait for
    its dongle, which hands what it found to the correction and the unplug watch (each looked again, three listings
    in all, each running rtl_test), and rtl_fm given that dongle and its correction."""
    D = receiver.Dongle
    pi = [D(0, "Realtek, RTL2838UHIDIR", "RTLADSB1"), D(1, "Realtek, RTL2838UHIDIR", "RTLAPRS1")]
    config = dict(receiver.DEFAULTS, ADSB_DONGLE="RTLADSB1", APRS_DONGLE="RTLAPRS1")
    listed, logged, started = [], [], []

    class Started(Exception):
        pass

    def popen(command, *args, **kwargs):
        started.append(command)
        raise Started

    saved = (receiver.list_dongles, receiver.read_config, receiver.CORRECTIONS_PATH, receiver.log, aprs.read_config,
             aprs.log, subprocess.Popen, aprs.PORT, aprs.RUN_DIR, aprs.APRS_STATUS_PATH)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            receiver.list_dongles = lambda: listed.append(True) or pi
            receiver.read_config = aprs.read_config = lambda path=receiver.CONFIG_PATH: dict(config)
            receiver.CORRECTIONS_PATH = os.path.join(tmp, "corrections.json")
            receiver.remember_correction("RTLAPRS1", 7, now=1000)
            receiver.log = aprs.log = logged.append
            subprocess.Popen = popen
            aprs.PORT, aprs.RUN_DIR, aprs.APRS_STATUS_PATH = 0, tmp, os.path.join(tmp, "aprs.json")
            try:
                aprs.main()
            except Started:
                pass
        finally:
            (receiver.list_dongles, receiver.read_config, receiver.CORRECTIONS_PATH, receiver.log, aprs.read_config,
             aprs.log, subprocess.Popen, aprs.PORT, aprs.RUN_DIR, aprs.APRS_STATUS_PATH) = saved
    equal((started[:1], len(listed)), ([["rtl_fm", "-d", "RTLAPRS1", "-p", "7", "-f", "144.39M", "-"]], 1),
          "rtl_fm on the APRS dongle, corrected, from one listing of the dongles")
    check(any("from dongle RTLAPRS1, correcting 7 ppm" in line for line in logged), f"and said so: {logged}")


def test_unplugging():
    """DongleWatch: rtl_fm hangs when its dongle is unplugged, so airbear-aprs watches the dongle's USB device itself."""
    D = receiver.Dongle
    with tempfile.TemporaryDirectory() as tmp:
        dev = os.path.join(tmp, "dev")
        os.makedirs(dev)

        def plug(port, serial, bus, device):
            return fake_sysfs(tmp, [(port, "0bda", "2838", serial, bus, device, f"usb/{port}")])

        plug("3-1", "12345678", "3", "6")
        sysfs = plug("1-1", "RTLAPRS1", "1", "3")
        dongles = [D(0, "Nooelec, NESDR SMArt v5", "12345678"), D(1, "Realtek, RTL2838UHIDIR", "RTLAPRS1")]
        watch = receiver.DongleWatch(dongles[0], dongles, root=sysfs)
        equal(watch.node, "/dev/bus/usb/003/006", "the APRS dongle's device node, from sysfs")
        # the node itself, under a temporary /dev
        watch.node = os.path.join(dev, "006")
        open(watch.node, "w").close()
        check(watch.present(), "present while its node is there")
        os.remove(watch.node)
        check(not watch.present(), "gone when its node goes, as when it's unplugged")

        # twins whose order sysfs can't confirm: by serial
        plug("3-1", "00000001", "3", "7")
        plug("1-1", "00000001", "1", "4")
        twins = [D(0, "Realtek, RTL2838UHIDIR", "00000001"), D(1, "Realtek, RTL2838UHIDIR", "00000002")]
        watch = receiver.DongleWatch(twins[1], twins, root=sysfs)
        equal(watch.node, None, "no node when sysfs can't say which dongle is which")
        check(not watch.present(), "and gone when no dongle has its serial")
        watch = receiver.DongleWatch(twins[0], twins, root=sysfs)
        check(watch.node is None or watch.present(), "present while one does")
        unplug(sysfs, "3-1")
        unplug(sysfs, "1-1")
        check(not receiver.DongleWatch(twins[0], twins, root=sysfs).present(), "and not once both are gone")

    # AIS-catcher's command line, from airbear-ais with a stand-in airbear command
    for ppm, expected in (("0", []), ("50", ["-p", "50"])):
        with tempfile.TemporaryDirectory() as tmp:
            def script(path, body):
                with open(path, "w") as out:
                    out.write("#!/bin/sh\n" + body)
                os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
            script(os.path.join(tmp, "airbear"), f'case "$1 $2 $3" in\n  "dongle ais index") echo 1 ;;\n'
                   f'  "correction ais ") echo {ppm} ;;\n  *) echo "unexpected: $*" >&2; exit 2 ;;\nesac\n')
            decoder = os.path.join(tmp, "decoder")
            script(decoder, 'for a in "$@"; do printf "%s\\n" "$a"; done\n')
            with open(os.path.join(LIB, "airbear-ais")) as source:
                text = source.read().replace("/usr/lib/airbear/AIS-catcher", decoder)
            launcher = os.path.join(tmp, "airbear-ais")
            script(launcher, text.split("\n", 1)[1])
            out = subprocess.run([launcher], capture_output=True, text=True, env={"PATH": f"{tmp}:/usr/bin:/bin"})
            equal(out.stdout.splitlines()[1:], ["-d:1"] + expected + ["-o", "0", "-S", "5010", "-X", "off", "-gr", "tuner",
                                                                      "auto", "rtlagc", "on"],
                  f"AIS-catcher's command line with {ppm} ppm to correct ({out.stderr.strip()})")


# MARK: - Direwolf (on a Pi)

def test_direwolf():
    """The real Direwolf, given packets gen_packets made instead of rtl_fm's audio, and the relay serving its terminal."""
    if not (shutil.which("direwolf") and shutil.which("gen_packets")):
        print("(Direwolf and gen_packets aren't here, so the test with the real Direwolf is skipped)")
        return
    with tempfile.TemporaryDirectory() as tmp:
        wav = os.path.join(tmp, "packets.wav")
        subprocess.run(["gen_packets", "-r", aprs.SAMPLE_RATE, "-o", wav], capture_output=True, check=True)
        with open(wav, "rb") as f:
            audio = f.read()[44:]  # the header; Direwolf reads raw samples from standard input
        _, command = aprs.commands("unused", "144.39M")
        command[command.index("-c") + 1] = DIREWOLF_CONF
        decoder = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = []
        named = threading.Event()

        def echo():
            for raw in decoder.stdout:
                line = raw.decode("utf-8", "replace")
                output.append(line)
                if aprs.terminal_path(line):
                    named.set()

        threading.Thread(target=echo, daemon=True).start()
        check(named.wait(10), "Direwolf names its terminal")
        if not named.is_set():
            decoder.kill()
            return
        path = next(aprs.terminal_path(line) for line in output if aprs.terminal_path(line))
        terminal = os.open(path, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK)

        server = receiver.LineServer(0)
        relay = aprs.Relay(server)
        client = socket.create_connection(("127.0.0.1", server.listener.getsockname()[1]))
        wait_until(lambda: server.clients)

        decoder.stdin.write(audio)
        decoder.stdin.close()
        deadline = time.time() + 20
        while time.time() < deadline:
            ready, _, _ = select.select([terminal], [], [], 0.5)
            if ready:
                try:
                    data = os.read(terminal, 4096)
                except OSError:
                    break
                if data:
                    relay.feed(data, time.time())
            elif decoder.poll() is not None:
                break
        decoded = sum(1 for line in output if "audio level" in line)
        check(decoded > 0, "Direwolf decodes gen_packets' packets")
        equal(relay.total, decoded, "every packet Direwolf decoded reaches the relay")

        client.settimeout(2)
        data = b""
        try:
            while True:
                chunk = client.recv(65536)
                if not chunk:
                    break
                data += chunk
        except socket.timeout:
            pass
        frames = [part for part in data.split(b"\xc0") if part]
        equal(len(frames), decoded, "and the client")
        check(all(b"The quick brown fox" in frame for frame in frames), "as Direwolf wrote them")
        print(f"Direwolf: {decoded} packets decoded, relayed and received")
        client.close()
        os.close(terminal)
        decoder.kill()


def main():
    test_relay_framing()
    test_relay_status()
    test_serving()
    test_settings_and_status()
    test_correction()
    test_start()
    test_unplugging()
    test_direwolf()
    return finish()


if __name__ == "__main__":
    sys.exit(main())
